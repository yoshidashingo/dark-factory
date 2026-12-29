import json
import hashlib
import os
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
import contextlib
import io
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from factory import cli, delivery, issue_intake, preview, risk, storage, workflow
from factory.sources import Repository
from factory.state import REVIEW_UNREAD


RUN_ID = "0123456789abcdef0123456789abcdef"
RECIPE = {
    "version": 1,
    "image": "python:3.12-slim",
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
    "health_path": "/",
    "checks": [
        {
            "id": "index_regression",
            "category": "acceptance",
            "description": "Check the pinned index page.",
            "argv": ["python3", "-I", "-c", "pass"],
            "regression_paths": ["index.html"],
        }
    ],
}
DEFAULT_SNAPSHOT_ROOT = workflow._default_snapshot_root


class FakeStore:
    def __init__(self, state, artifacts, run_dir):
        self.state = state
        self.artifacts = artifacts
        self.directory = run_dir

    def load(self, _run_id):
        return self.state

    def get_artifact(self, _run_id, stage):
        return self.artifacts[stage]

    def run_dir(self, _run_id):
        return self.directory


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.repo_root = root / "target-repo"
        self.repo_root.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Factory Fixture")
        self._git("config", "user.email", "fixture@example.invalid")
        self._git("config", "remote.origin.url", "https://github.com/example/repo.git")
        (self.repo_root / "index.html").write_text("base\n", encoding="utf-8")
        self._git("add", "index.html")
        self._git("commit", "-m", "base")
        self.base_sha = self._git_text("rev-parse", "HEAD")
        self._git("checkout", "-b", f"factory/{RUN_ID}")
        (self.repo_root / "index.html").write_text("candidate\n", encoding="utf-8")
        self._git("commit", "-am", "candidate")
        self.candidate_sha = self._git_text("rev-parse", "HEAD")
        self.tree_sha = self._git_text("rev-parse", "HEAD^{tree}")
        self._git("checkout", "main")
        self.repo = Repository(self.repo_root)
        self.snapshot_root = root / "factory-snapshots"
        snapshot_patcher = patch(
            "factory.workflow._default_snapshot_root",
            return_value=self.snapshot_root,
        )
        snapshot_patcher.start()
        self.addCleanup(snapshot_patcher.stop)
        repo_identity = hashlib.sha256(os.fsencode(str(self.repo.root.resolve()))).hexdigest()
        self.snapshot_root.mkdir(mode=0o700)
        repo_snapshot_root = self.snapshot_root / repo_identity
        repo_snapshot_root.mkdir(mode=0o700)
        run_snapshot_root = repo_snapshot_root / RUN_ID
        run_snapshot_root.mkdir(mode=0o700)
        self.snapshot = run_snapshot_root / "snapshot-1-fixture"
        self.snapshot.mkdir(mode=0o700)
        (self.snapshot / "index.html").write_text("candidate\n", encoding="utf-8")
        manifest = workflow._snapshot_manifest(self.snapshot)
        graph_artifact = {"revision": self.base_sha, "nodes": [], "edges": []}
        edits = [{"path": "index.html", "content": "candidate\n"}]
        normalized_recipe = preview.normalize_recipe(RECIPE)
        recipe_digest = delivery.canonical_sha256(normalized_recipe)
        change_risk = {
            "schema_version": risk.REPORT_SCHEMA_VERSION,
            "band": "medium",
            "reasons": ["business_logic_change"],
            "base_revision": self.base_sha,
            "graph_digest": delivery.canonical_sha256(graph_artifact),
            "edit_digest": delivery.canonical_sha256(edits),
            "recipe_digest": recipe_digest,
            "changed_paths": ["index.html"],
            "affected_paths": ["index.html"],
            "omissions": [],
            "investigation": {
                "initial_reasons": [],
                "final_reasons": [],
                "reread_paths": [],
            },
        }
        change_risk_digest = delivery.canonical_sha256(change_risk)
        snapshot_digest = delivery.canonical_sha256(manifest)
        image_id = "sha256:" + "b" * 64
        regression_evidence = {
            "schema_version": 1,
            "candidate_snapshot_digest": snapshot_digest,
            "image_id": image_id,
            "recipe_digest": recipe_digest,
            "change_risk_digest": change_risk_digest,
            "check_ids": ["index_regression"],
            "results": [
                {
                    "id": "index_regression",
                    "passed": True,
                    "exit_code": 0,
                    "timed_out": False,
                }
            ],
        }
        self.run_dir = root / "state" / "runs" / RUN_ID
        self.run_dir.mkdir(parents=True)
        self.artifacts = {
            "graph": graph_artifact,
            "spec": {
                "operator_scenario_sha256": None,
                "recipe_digest": recipe_digest,
                "acceptance_mapping_status": "evaluated",
            },
            "implement": {
                "base_revision": self.base_sha,
                "edits": edits,
                "agent": {"session_id": "worker-implement"},
                "graph_digest": change_risk["graph_digest"],
                "edit_digest": change_risk["edit_digest"],
                "recipe_digest": recipe_digest,
                "change_risk": change_risk,
            },
            "preview": {
                "revision": self.base_sha,
                "commit": self.candidate_sha,
                "tree": self.tree_sha,
                "branch": f"factory/{RUN_ID}",
                "snapshot_path": str(self.snapshot),
                "snapshot_manifest": manifest,
                "snapshot_digest": snapshot_digest,
                "recipe": normalized_recipe,
                "recipe_digest": recipe_digest,
                "health": {"image_id": image_id},
                "change_risk_digest": change_risk_digest,
                "regression_check_ids": ["index_regression"],
                "operator_scenario_sha256": None,
            },
            "verify": {
                "recipe_digest": recipe_digest,
                "snapshot_digest": snapshot_digest,
                "checks": [{"id": "index_regression", "category": "acceptance", "passed": True}],
                "deterministic_checks": [{"id": "same_snapshot", "passed": True}],
                "operator_scenario_sha256": None,
                "operator_scenario_checks": [],
                "change_risk": change_risk,
                "change_risk_digest": change_risk_digest,
                "regression_evidence": regression_evidence,
            },
        }
        self.state = {
            "run_id": RUN_ID,
            "revision": self.base_sha,
            "stages": {
                stage: {
                    "status": "passed",
                    "artifact_sha256": f"{index:064x}",
                    "review_sha256": f"{index + 10:064x}",
                    "prerequisites": {},
                    "artifact": self.artifacts[stage],
                }
                for index, stage in (
                    (1, "graph"),
                    (2, "spec"),
                    (3, "implement"),
                    (4, "preview"),
                    (5, "verify"),
                )
            },
            "checks": {"verify": [{"id": "chain", "passed": True}]},
            "reviews": {
                "implement": {"verdict": "PASS", "session_id": "reviewer-implement"},
                "verify": {"verdict": "PASS"},
            },
            "approval_requirements": ["verify"],
            "operator_approvals": {
                "verify": {
                    "stage": "verify",
                    "artifact_sha256": f"{5:064x}",
                    "review_sha256": f"{15:064x}",
                    "prerequisites": {},
                }
            },
        }
        self.state["stages"]["graph"]["artifact_sha256"] = delivery.canonical_sha256(
            graph_artifact
        )
        self.state["stages"]["implement"]["artifact_sha256"] = delivery.canonical_sha256(
            self.artifacts["implement"]
        )
        self.store = FakeStore(self.state, self.artifacts, self.run_dir)

    def test_approved_snapshot_ignores_tmpdir_and_missing_copy_names_rebuild_action(self):
        snapshot_root_before = DEFAULT_SNAPSHOT_ROOT()
        with patch.dict(os.environ, {"TMPDIR": str(Path(self.temporary.name) / "different-tmp")}):
            self.assertEqual(DEFAULT_SNAPSHOT_ROOT(), snapshot_root_before)

        verifier = object.__new__(workflow.Factory)
        verifier.repo = self.repo
        verifier._snapshot_parent = lambda _run_id, create=False: self.snapshot.parent
        with patch.dict(os.environ, {"TMPDIR": str(Path(self.temporary.name) / "different-tmp")}):
            resolved = workflow.Factory._verified_snapshot(
                verifier, self.artifacts["preview"], RUN_ID
            )
        self.assertEqual(resolved, self.snapshot.resolve())

        (self.snapshot / "index.html").unlink()
        self.snapshot.rmdir()
        with self.assertRaisesRegex(
            workflow.WorkflowError,
            "Approved preview snapshot is unavailable or outside its run directory; rebuild preview in a fresh run",
        ):
            workflow.Factory._verified_snapshot(verifier, self.artifacts["preview"], RUN_ID)

    def _git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_root,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _git_text(self, *args):
        return self._git(*args).stdout.decode("ascii").strip()

    def run_delivery_cli(self, arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "Repository", return_value=self.repo),
            patch.object(cli, "Store", return_value=self.store),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(arguments)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_receipt_round_trip_detects_tampering_and_unsupported_versions(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(delivery.verify_receipt(receipt), receipt)
        self.assertEqual(
            delivery.verify_receipt_against_run(receipt, self.repo, self.store), receipt
        )
        changed = json.loads(json.dumps(receipt))
        changed["verification"]["checks"][0]["passed"] = False
        with self.assertRaisesRegex(delivery.DeliveryError, "digest"):
            delivery.verify_receipt(changed)
        unsupported = dict(receipt, schema_version=999)
        with self.assertRaisesRegex(delivery.DeliveryError, "version"):
            delivery.verify_receipt(unsupported)

    def test_receipt_verify_cli_binds_receipt_to_explicit_run_before_reconstruction(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        receipt_path = Path(self.temporary.name) / "verification-receipt.json"
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        command = [
            "delivery",
            "verify",
            "--repo",
            str(self.repo.root),
            "--run",
            RUN_ID,
            "--receipt",
            str(receipt_path),
        ]

        with patch.object(delivery, "create_receipt", wraps=delivery.create_receipt) as reconstruct:
            code, output, error = self.run_delivery_cli(command)
            self.assertEqual((code, error), (0, ""))
            self.assertTrue(json.loads(output)["valid"])
            self.assertEqual(reconstruct.call_count, 1)

        other_run = "f" * 32
        mismatched_command = [*command]
        mismatched_command[mismatched_command.index(RUN_ID)] = other_run
        with patch.object(delivery, "create_receipt", wraps=delivery.create_receipt) as reconstruct:
            code, output, error = self.run_delivery_cli(mismatched_command)
            self.assertEqual(code, 1)
            self.assertEqual(output, "")
            self.assertEqual(json.loads(error)["error"], "operation_failed")
            reconstruct.assert_not_called()

    def test_v1_receipt_remains_readable_but_cannot_prove_current_run(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        legacy = json.loads(json.dumps(receipt))
        legacy["schema_version"] = 1
        legacy["verification"].pop("change_risk")
        for stage in ("graph", "implement"):
            for field in ("artifact_sha256", "review_sha256"):
                legacy["provenance"].pop(f"{stage}_{field}")
        legacy.pop("receipt_sha256")
        legacy["receipt_sha256"] = delivery.canonical_sha256(legacy)
        self.assertEqual(delivery.verify_receipt(legacy), legacy)
        with self.assertRaisesRegex(delivery.DeliveryError, "Version 1 receipts"):
            delivery.verify_receipt_against_run(legacy, self.repo, self.store)

    def test_receipt_rejects_a_candidate_ref_that_moved_after_review(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        self._git("update-ref", f"refs/heads/factory/{RUN_ID}", self.base_sha)
        with self.assertRaisesRegex(delivery.DeliveryError, "candidate ref"):
            delivery.verify_receipt_against_run(receipt, self.repo, self.store)

    def test_a_run_with_an_unread_review_gets_no_receipt(self):
        delivery.create_receipt(self.repo, self.store, RUN_ID)
        self.state["stages"]["spec"]["history"] = [
            {"status": "failed", "cause": {"type": "AgentError", "message": f"fixed. {REVIEW_UNREAD}"}},
            {"status": "passed"},
        ]
        with self.assertRaisesRegex(delivery.DeliveryError, "verdict is unknown") as caught:
            delivery.create_receipt(self.repo, self.store, RUN_ID)
        self.assertEqual(caught.exception.reason_code, "review_unread")
        self.assertNotIn("factory start", delivery.NEXT_ACTIONS["review_unread"])

    def test_the_unread_check_only_reads_the_intake_database(self):
        def refusal():
            try:
                delivery._refuse_unread(self.repo, state)
            except delivery.DeliveryError as exc:
                return exc.reason_code or str(exc)

        invalid = "Saved issue intake evidence is invalid"
        state = {"run_id": RUN_ID, "issue_sha256": "c" * 64, "stages": {}}
        store = issue_intake.IssueIntakeStore(self.repo.state_dir)
        self.assertIsNone(refusal())
        self.assertFalse(store.path.exists())
        storage.ensure_private(self.repo.state_dir)

        def add(*payloads):
            with closing(sqlite3.connect(store.path)) as db, db:
                store._schema(db)
                db.executemany(
                    "INSERT INTO intake_decisions (decision_id, run_id, issue_sha256, input_sha256, outcome, status, "
                    "created_at_ms, payload) VALUES (?, ?, ?, 'x', 'hold', 'provisional', 1, ?)",
                    [(str(uuid.uuid4()), RUN_ID, "c" * 64, payload) for payload in payloads])

        passed = json.dumps({"review_verdict": "PASS", "reviewer_session_id": "reviewer"})
        add(passed)
        store.path.chmod(0o400)
        self.assertIsNone(refusal())
        store.path.chmod(0o600)
        add(json.dumps({"review_verdict": None, "reviewer_session_id": issue_intake._UNREAD_SESSION}), passed)
        store.path.chmod(0o400)
        before = store.path.read_bytes()
        self.assertEqual(refusal(), "review_unread")
        self.assertEqual(store.path.read_bytes(), before)
        store.path.chmod(0o600)
        add("not JSON")
        self.assertEqual(refusal(), invalid)
        store.path.write_bytes(b"not a database" * 100)
        self.assertEqual(refusal(), invalid)
        store.path.unlink()
        store.path.symlink_to(self.repo.state_dir / "missing.sqlite3")
        self.assertEqual(refusal(), invalid)
        store.path.unlink()
        store.path.mkdir()
        self.assertEqual(refusal(), invalid)
        store.path.rmdir()

    def test_an_unread_review_stops_the_local_provider_with_and_without_an_approval(self):
        adapter = delivery.LocalProviderAdapter(self.repo, self.store, RUN_ID)
        adapter.start(expires_at=200, now=100)  # the approval is valid, so nothing else refuses this run
        adapter.path.unlink()
        self.state["stages"]["spec"]["history"] = [
            {"status": "failed", "cause": {"type": "AgentError", "message": f"fixed. {REVIEW_UNREAD}"}}]
        for approvals in (self.state["operator_approvals"], {}):
            self.state["operator_approvals"] = approvals
            with self.subTest(approved=bool(approvals)):
                with self.assertRaises(delivery.DeliveryError) as caught:
                    adapter.start(expires_at=200, now=100)
                self.assertEqual(caught.exception.reason_code, "review_unread")
                self.assertFalse(adapter.path.exists())

    def test_receipt_and_operator_scenario_are_bound_through_the_cli(self):
        scenario_path = Path(self.temporary.name) / "operator-holdout.json"
        scenario_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [
                        {"path": "tests/checkout.py", "content": "assert True\n"}
                    ],
                    "checks": [
                        {
                            "id": "checkout-holdout",
                            "category": "acceptance",
                            "description": "Check the external checkout scenario.",
                            "file": "tests/checkout.py",
                            "argv": [
                                "python3",
                                "-I",
                                "/factory-holdout/tests/checkout.py",
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        scenario = delivery.load_holdout_scenario(scenario_path, self.repo.root)
        scenario_check = {"id": "checkout-holdout", "passed": True}
        self.artifacts["spec"]["operator_scenario_sha256"] = scenario["sha256"]
        self.artifacts["preview"]["operator_scenario_sha256"] = scenario["sha256"]
        self.artifacts["preview"]["operator_scenario_checks"] = [scenario_check]
        self.artifacts["verify"]["operator_scenario_sha256"] = scenario["sha256"]
        self.artifacts["verify"]["operator_scenario_checks"] = [scenario_check]

        code, output, error = self.run_delivery_cli(
            [
                "delivery",
                "receipt",
                "--repo",
                str(self.repo.root),
                "--run",
                RUN_ID,
                "--holdout-scenario",
                str(scenario_path),
            ]
        )
        self.assertEqual((code, error), (0, ""))
        receipt = json.loads(output)
        self.assertEqual(
            receipt["identity"]["operator_scenario_sha256"], scenario["sha256"]
        )
        self.assertIn(
            {"kind": "operator_scenario", "id": "checkout-holdout", "passed": True},
            receipt["verification"]["checks"],
        )

        receipt_path = Path(self.temporary.name) / "verification-receipt.json"
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        code, output, error = self.run_delivery_cli(
            [
                "delivery",
                "verify",
                "--repo",
                str(self.repo.root),
                "--run",
                RUN_ID,
                "--receipt",
                str(receipt_path),
                "--holdout-scenario",
                str(scenario_path),
            ]
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["trust"], "local_integrity_only")

    def test_medium_run_judged_by_older_risk_rules_cannot_create_a_receipt(self):
        issued = delivery.create_receipt(self.repo, self.store, RUN_ID)
        evidence = issued["verification"]["change_risk"]
        evidence["report"]["schema_version"] = 1
        evidence["report_sha256"] = delivery.canonical_sha256(evidence["report"])
        evidence["regression_evidence"]["change_risk_digest"] = evidence["report_sha256"]
        issued.pop("receipt_sha256")
        issued["receipt_sha256"] = delivery.canonical_sha256(issued)
        with self.assertRaisesRegex(delivery.DeliveryError, "older change-risk rules"):
            delivery.verify_receipt(issued)

        implement = self.artifacts["implement"]
        verify = self.artifacts["verify"]
        for version in (risk.REPORT_SCHEMA_VERSION, 2, 1):
            with self.subTest(version=version):
                # Rebind every digest so that only the rule version differs.
                implement["change_risk"]["schema_version"] = version
                digest = delivery.canonical_sha256(implement["change_risk"])
                self.artifacts["preview"]["change_risk_digest"] = digest
                verify["change_risk"] = implement["change_risk"]
                verify["change_risk_digest"] = digest
                verify["regression_evidence"]["change_risk_digest"] = digest
                self.state["stages"]["implement"]["artifact_sha256"] = delivery.canonical_sha256(implement)
                if version != risk.REPORT_SCHEMA_VERSION:
                    with self.assertRaisesRegex(delivery.DeliveryError, "no valid reviewed verification chain") as caught:
                        delivery.create_receipt(self.repo, self.store, RUN_ID)
                    self.assertEqual(caught.exception.reason_code, "new_run_required")
                else:
                    delivery.create_receipt(self.repo, self.store, RUN_ID)

    def test_receipt_that_predates_a_control_file_rule_names_the_old_rules(self):
        created = json.dumps(delivery.create_receipt(self.repo, self.store, RUN_ID))

        def verify(rebind=True, **changes):
            issued = json.loads(created)
            evidence = issued["verification"]["change_risk"]
            approval = changes.pop("approval", None)
            if approval:
                evidence.update(approval=approval, rollback_plan_sha256="a" * 64)
            evidence["report"].update(changes)
            if rebind:
                evidence["report_sha256"] = delivery.canonical_sha256(evidence["report"])
                evidence["regression_evidence"]["change_risk_digest"] = evidence["report_sha256"]
            issued.pop("receipt_sha256")
            issued["receipt_sha256"] = delivery.canonical_sha256(issued)
            return delivery.verify_receipt(issued)

        skill = ["skills/x/SKILL.md"]
        for band, reasons in (("low", ["inert_document_only"]), ("medium", ["business_logic_change"])):
            with self.subTest(band=band), self.assertRaisesRegex(delivery.DeliveryError, "older change-risk rules"):
                verify(band=band, reasons=reasons, changed_paths=skill)
        for band in ("medium", "high"):
            with self.subTest(older=band), self.assertRaisesRegex(delivery.DeliveryError, "older change-risk rules"):
                verify(band=band, schema_version=2, approval="approved" if band == "high" else None)
        # An approved high receipt for the same file stays valid.
        verify(band="high", reasons=["agent_instruction_signal"], changed_paths=skill, approval="approved")
        for changed in (None, 7, "skills/x/SKILL.md", {}, [None], [[1]], [*skill, [1]], ["../SKILL.md"]):
            with self.subTest(changed=changed), self.assertRaisesRegex(delivery.DeliveryError, "binding or approval"):
                verify(changed_paths=changed)
        for band in ([], {}, None):
            with self.subTest(band=band), self.assertRaisesRegex(delivery.DeliveryError, "binding or approval"):
                verify(rebind=False, band=band)
        with self.assertRaisesRegex(delivery.DeliveryError, "binding or approval"):
            verify(approval=["approved"])

    def test_version_two_receipt_cannot_plan_a_draft_pr(self):
        # A copy: the fixture store hands out its own report objects.
        receipt = json.loads(json.dumps(delivery.create_receipt(self.repo, self.store, RUN_ID)))
        evidence = receipt["verification"]["change_risk"]
        evidence["report"]["schema_version"] = 2
        evidence["report_sha256"] = delivery.canonical_sha256(evidence["report"])
        evidence["regression_evidence"]["change_risk_digest"] = evidence["report_sha256"]
        receipt.pop("receipt_sha256")
        receipt["receipt_sha256"] = delivery.canonical_sha256(receipt)
        with self.assertRaisesRegex(delivery.DeliveryError, "older change-risk rules"):
            delivery.create_draft_pr_plan(
                self.repo, self.store, RUN_ID, target_repository="example/repo",
                target_ref="main", target_sha=self.base_sha, receipt=receipt,
            )
        self.assertFalse((self.run_dir / "draft-pr-plan.json").exists())

    def test_draft_pr_plan_is_idempotent_and_checks_target_identity(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        args = {
            "target_repository": "example/repo",
            "target_ref": "main",
            "target_sha": self.base_sha,
            "receipt": receipt,
        }
        first = delivery.create_draft_pr_plan(self.repo, self.store, RUN_ID, **args)
        second = delivery.create_draft_pr_plan(self.repo, self.store, RUN_ID, **args)
        self.assertEqual(first, second)
        self.assertEqual((self.run_dir / "draft-pr-plan.json").exists(), True)
        with self.assertRaisesRegex(delivery.DeliveryError, "repository"):
            delivery.create_draft_pr_plan(
                self.repo,
                self.store,
                RUN_ID,
                **dict(args, target_repository="other/repo"),
            )
        with self.assertRaisesRegex(delivery.DeliveryError, "SHA"):
            delivery.create_draft_pr_plan(
                self.repo,
                self.store,
                RUN_ID,
                **dict(args, target_sha=self.candidate_sha),
            )

    def test_draft_pr_plan_is_not_written_without_current_operator_approval(self):
        receipt = delivery.create_receipt(self.repo, self.store, RUN_ID)
        args = {
            "target_repository": "example/repo",
            "target_ref": "main",
            "target_sha": self.base_sha,
            "receipt": receipt,
        }
        self.state["operator_approvals"].pop("verify")
        with self.assertRaisesRegex(delivery.DeliveryError, "operator approval"):
            delivery.create_draft_pr_plan(self.repo, self.store, RUN_ID, **args)
        self.assertFalse((self.run_dir / "draft-pr-plan.json").exists())

    def test_local_provider_checks_expiry_candidate_and_stop_state(self):
        adapter = delivery.LocalProviderAdapter(self.repo, self.store, RUN_ID)
        record = adapter.start(expires_at=1_700_000_100, now=1_700_000_000)
        self.assertEqual(record["source_revision"], self.base_sha)
        self.assertEqual(record["candidate_ref"], f"refs/heads/factory/{RUN_ID}")
        self.assertEqual(record["candidate_sha"], self.candidate_sha)
        self.assertEqual(
            record["receipt_sha256"],
            delivery.create_receipt(self.repo, self.store, RUN_ID)["receipt_sha256"],
        )
        self.assertEqual(
            adapter.start(expires_at=1_700_000_100, now=1_700_000_001), record
        )
        self.assertEqual(adapter.validate(now=1_700_000_050), record)
        with self.assertRaisesRegex(delivery.DeliveryError, "expired"):
            adapter.validate(now=1_700_000_100)
        stopped = adapter.stop(now=1_700_000_060)
        self.assertEqual(stopped["state"], "stopped")
        with self.assertRaisesRegex(delivery.DeliveryError, "stopped"):
            adapter.validate(now=1_700_000_070)

    def test_local_provider_rejects_candidate_ref_drift_after_start(self):
        adapter = delivery.LocalProviderAdapter(self.repo, self.store, RUN_ID)
        adapter.start(expires_at=1_700_000_100, now=1_700_000_000)
        self._git("update-ref", f"refs/heads/factory/{RUN_ID}", self.base_sha)
        with self.assertRaisesRegex(delivery.DeliveryError, "candidate ref"):
            adapter.validate(now=1_700_000_050)

    def test_local_provider_rejects_stale_operator_approval_after_start(self):
        adapter = delivery.LocalProviderAdapter(self.repo, self.store, RUN_ID)
        adapter.start(expires_at=1_700_000_100, now=1_700_000_000)
        self.state["operator_approvals"].pop("verify")
        with self.assertRaisesRegex(delivery.DeliveryError, "operator approval"):
            adapter.validate(now=1_700_000_050)

    def test_scenario_is_external_digest_pinned_and_kept_separate_from_candidate(self):
        scenario_path = Path(self.temporary.name) / "holdout.json"
        test_content = "assert open('/workspace/index.html').read() == 'candidate\\n'\n"
        scenario_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [{"path": "tests/checkout.py", "content": test_content}],
                    "checks": [
                        {
                            "id": "checkout-acceptance",
                            "category": "acceptance",
                            "description": "Check the pinned candidate page.",
                            "file": "tests/checkout.py",
                            "argv": [
                                "python3",
                                "-I",
                                "/factory-holdout/tests/checkout.py",
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        scenario = delivery.load_holdout_scenario(scenario_path, self.repo.root)
        self.assertEqual(delivery.load_holdout_scenario(scenario_path, self.repo.root), scenario)
        pinned_state = {
            "stages": {
                "spec": {"artifact": {"operator_scenario_sha256": scenario["sha256"]}}
            }
        }
        verifier = object.__new__(workflow.Factory)
        verifier._holdout_scenario = scenario
        self.assertEqual(verifier._pinned_holdout_scenario(pinned_state), scenario)
        changed_path = Path(self.temporary.name) / "changed-holdout.json"
        changed_content = test_content.replace("candidate", "changed candidate")
        changed_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [{"path": "tests/checkout.py", "content": changed_content}],
                    "checks": [
                        {
                            "id": "checkout-acceptance",
                            "category": "acceptance",
                            "description": "Check the pinned candidate page.",
                            "file": "tests/checkout.py",
                            "argv": ["python3", "-I", "/factory-holdout/tests/checkout.py"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        changed_scenario = delivery.load_holdout_scenario(changed_path, self.repo.root)
        verifier._holdout_scenario = changed_scenario
        self.assertEqual(changed_scenario["checks"][0]["id"], scenario["checks"][0]["id"])
        self.assertNotEqual(changed_scenario["sha256"], scenario["sha256"])
        with self.assertRaisesRegex(workflow.WorkflowError, "differs from the approved specification"):
            verifier._pinned_holdout_scenario(pinned_state)
        command = delivery.holdout_commands(scenario)[0]
        self.assertEqual(command["argv"][2], "/factory-holdout/tests/checkout.py")
        spec_summary = workflow._review_summary(
            "spec",
            {
                "summary": "fixture",
                "criteria": [],
                "lean": {},
                "recipe_digest": "a" * 64,
                "acceptance_mapping_status": "evaluated",
                "operator_scenario_sha256": scenario["sha256"],
            },
        )
        self.assertNotIn(test_content, json.dumps(spec_summary))
        self.assertNotIn("operator_scenario_sha256", spec_summary)
        with delivery.materialize_holdout_scenario(scenario) as mounted:
            self.assertEqual(
                (mounted / "tests" / "checkout.py").read_text(encoding="utf-8"),
                test_content,
            )
            self.assertNotEqual(mounted, self.snapshot)

    def test_scenario_rejects_casefold_collisions_and_reserved_windows_names(self):
        scenario_path = Path(self.temporary.name) / "invalid-holdout.json"
        base = {
            "schema_version": 1,
            "files": [
                {"path": "Readme.py", "content": "pass\n"},
                {"path": "README.py", "content": "pass\n"},
            ],
            "checks": [
                {"id": "one", "category": "static", "description": "One.", "file": "Readme.py"}
            ],
        }
        scenario_path.write_text(json.dumps(base), encoding="utf-8")
        with self.assertRaisesRegex(delivery.DeliveryError, "collision"):
            delivery.load_holdout_scenario(scenario_path, self.repo.root)
        base["files"] = [{"path": "NUL.txt", "content": "pass\n"}]
        base["checks"][0]["file"] = "NUL.txt"
        scenario_path.write_text(json.dumps(base), encoding="utf-8")
        with self.assertRaisesRegex(delivery.DeliveryError, "safe relative"):
            delivery.load_holdout_scenario(scenario_path, self.repo.root)

    def test_scenario_paths_fail_closed_with_typed_errors(self):
        scenario_path = Path(self.temporary.name) / "valid-holdout.json"
        scenario_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [{"path": "tests/check.py", "content": "pass\n"}],
                    "checks": [
                        {
                            "id": "check",
                            "category": "static",
                            "description": "Run the pinned script.",
                            "file": "tests/check.py",
                            "argv": [
                                "python3",
                                "-I",
                                "/factory-holdout/tests/check.py",
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        missing_scenario = Path(self.temporary.name) / "missing-holdout.json"
        with self.assertRaises(delivery.DeliveryError):
            delivery.load_holdout_scenario(missing_scenario, self.repo.root)
        with self.assertRaises(delivery.DeliveryError):
            delivery.load_holdout_scenario(str(scenario_path) + "\x00", self.repo.root)
        with self.assertRaises(delivery.DeliveryError):
            delivery.load_holdout_scenario(scenario_path, str(self.repo.root) + "\x00")

        scenario_link = Path(self.temporary.name) / "holdout-link.json"
        scenario_link.symlink_to(scenario_path)
        with self.assertRaisesRegex(delivery.DeliveryError, "symlink"):
            delivery.load_holdout_scenario(scenario_link, self.repo.root)

        repo_link = Path(self.temporary.name) / "repo-link"
        repo_link.symlink_to(self.repo.root, target_is_directory=True)
        with self.assertRaisesRegex(delivery.DeliveryError, "symlink"):
            delivery.load_holdout_scenario(scenario_path, repo_link)

        invalid_repo = Path(self.temporary.name) / "not-a-repository"
        invalid_repo.mkdir()
        with self.assertRaises(delivery.DeliveryError):
            delivery.load_holdout_scenario(scenario_path, invalid_repo)

    def test_preview_mounts_operator_scenario_separately_and_runs_exact_path(self):
        candidate = Path(self.temporary.name) / "candidate"
        candidate.mkdir()
        (candidate / "tests").mkdir()
        (candidate / "tests" / "checkout.py").write_text("candidate shadow\n", encoding="utf-8")
        holdout = Path(self.temporary.name) / "holdout"
        holdout.mkdir()
        (holdout / "tests").mkdir()
        (holdout / "tests" / "checkout.py").write_text("operator test\n", encoding="utf-8")
        deployment = preview.PreviewDeployment(candidate, RECIPE, holdout_snapshot=holdout)
        deployment.image_id = "sha256:" + "c" * 64
        deployment.context = "default"
        deployment._docker_host = "unix:///tmp/docker.sock"
        deployment._environment = {}
        with patch.object(
            deployment,
            "_docker",
            return_value={"stdout": "a" * 12, "returncode": 0, "timed_out": False},
        ) as docker:
            deployment._start_container()
            argv = docker.call_args.args
        mounts = [argv[index + 1] for index, value in enumerate(argv[:-1]) if value == "--mount"]
        self.assertEqual(len(mounts), 2)
        self.assertTrue(any("dst=/workspace,readonly" in mount for mount in mounts))
        self.assertTrue(any("dst=/factory-holdout,readonly" in mount for mount in mounts))
        with patch.object(
            deployment,
            "_docker",
            return_value={
                "stdout": "",
                "stderr": "",
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
                "returncode": 0,
                "timed_out": False,
                "duration_seconds": 0.01,
            },
        ) as docker:
            result = deployment.run_holdout_checks(
                [
                    {
                        "id": "checkout",
                        "category": "acceptance",
                        "description": "Run the independent checkout test.",
                    "argv": ["python3", "-I", "/factory-holdout/tests/checkout.py"],
                        "timeout_seconds": 5,
                    }
                ]
            )
        self.assertTrue(result[0]["passed"])
        self.assertIn("/factory-holdout/tests/checkout.py", docker.call_args.args)
        self.assertNotIn("/workspace/tests/checkout.py", docker.call_args.args)


if __name__ == "__main__":
    unittest.main()
