import contextlib
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.state import (
    BlockedArtifactReplayError,
    RetryReasonRequiredError,
    MAX_STAGE_ATTEMPTS,
    STAGES,
    StateError,
    Store,
    _digest,
    spec_acceptance_mapping_projection,
)
from factory import risk
from factory.self_host import issue_digest


def issue_record(number=12):
    return {
        "number": number,
        "title": "Improve the checkout flow",
        "body": "Keep the change scoped to the checkout flow.",
        "url": f"https://github.com/example/project/issues/{number}",
        "state": "open",
    }


def artifact_for(stage, worker_session=None):
    artifact = {"stage": stage, "summary": f"{stage} output"}
    if worker_session is not None:
        artifact["agent"] = {"session_id": worker_session}
    return artifact


def review_for(stage, verdict="PASS", reviewer_session=None):
    return {
        "verdict": verdict,
        "evidence": [f"reviewed {stage}"],
        "session_id": reviewer_session or f"reviewer-{stage}",
        "checks": [{"name": "fixture-check", "passed": verdict == "PASS"}],
        "request_settings": {"model": "fixture-model", "effort": "standard"},
    }


def self_host_record(issue=None, revision="a" * 40):
    issue = issue or issue_record()
    return {
        "schema_version": 1,
        "repo_sha256": "1" * 64,
        "grant_sha256": "2" * 64,
        "base_revision": revision,
        "issue": "example/project#12",
        "issue_sha256": issue_digest(issue, revision),
        "paths": ["README.md"],
        "runner_sha256": "3" * 64,
        "recipe_sha256": "4" * 64,
        "image_id": "sha256:" + "5" * 64,
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.store = Store(Path(self.tempdir.name) / "state")
        self.run_id = self.store.create("a" * 40)

    def run_fixture_stage(self, stage, verdict="PASS"):
        worker = f"worker-{stage}"

        def produce(state):
            artifact = artifact_for(stage, worker)
            if stage == "spec":
                artifact.update(
                    {"recipe_digest": None, "acceptance_mapping_status": "unevaluated"}
                )
            elif stage == "implement":
                graph = state["stages"]["graph"]["artifact"]
                edits = [{"path": "README.md", "content": "Document the behavior.\n"}]
                recipe_digest = _digest(None)
                report = {
                    "schema_version": 1,
                    "band": "low",
                    "reasons": ["inert_document_only"],
                    "base_revision": state["revision"],
                    "graph_digest": _digest(graph),
                    "edit_digest": _digest(edits),
                    "recipe_digest": recipe_digest,
                    "changed_paths": ["README.md"],
                    "affected_paths": ["README.md"],
                    "omissions": [],
                    "investigation": {
                        "initial_reasons": [],
                        "final_reasons": [],
                        "reread_paths": [],
                    },
                }
                self.assertTrue(
                    risk.validate_change_risk(
                        report,
                        base_revision=state["revision"],
                        graph_digest=_digest(graph),
                        edit_digest=_digest(edits),
                        recipe_digest=recipe_digest,
                        changed_paths=["README.md"],
                    )
                )
                artifact.update(
                    {
                        "base_revision": state["revision"],
                        "edits": edits,
                        "graph_digest": _digest(graph),
                        "edit_digest": _digest(edits),
                        "recipe_digest": recipe_digest,
                        "change_risk": report,
                    }
                )
            return artifact

        return self.store.run_stage(
            self.run_id,
            stage,
            produce,
            lambda _artifact, _state: review_for(stage, verdict, f"reviewer-{stage}"),
        )


    def test_store_construction_and_invalid_run_creation_do_not_create_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / "state"
            store = Store(state_dir)
            self.assertFalse(state_dir.exists())

            with self.assertRaisesRegex(StateError, "revision"):
                store.create("not-a-git-object")
            self.assertFalse(state_dir.exists())

            run_id = store.create("b" * 40)
            self.assertTrue(store.runs_dir.is_dir())
            self.assertEqual(store.load(run_id)["revision"], "b" * 40)

    def test_read_only_load_does_not_recreate_a_vanished_database(self):
        run_dir = self.store.run_dir(self.run_id)
        db_path = run_dir / "state.sqlite3"
        db_path.unlink()
        with patch.object(self.store, "run_dir", return_value=run_dir):
            with self.assertRaises(StateError):
                self.store.load(self.run_id)
        self.assertFalse(db_path.exists())

    def test_v1_runs_remain_unchanged_and_reject_scope_injection(self):
        state = self.store.load(self.run_id)
        self.assertEqual(state["schema_version"], 1)
        self.assertNotIn("self_host_scope", state)
        with self.assertRaisesRegex(StateError, "Cannot add"):
            self.store.bind_issue(self.run_id, issue_record(), self_host=self_host_record())
        with self.assertRaisesRegex(StateError, "Cannot add"):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: artifact_for("analyze"),
                lambda artifact, _state: review_for(artifact["stage"]),
                self_host=self_host_record(),
            )
        self.assertEqual(self.store.load(self.run_id)["schema_version"], 1)

    def test_scoped_v2_run_requires_exact_scope_before_issue_or_cached_stage(self):
        scope = self_host_record()
        with self.assertRaisesRegex(StateError, "base does not match"):
            self.store.create("b" * 40, self_host=scope)
        run_id = self.store.create("a" * 40, self_host=scope)
        state = self.store.load(run_id)
        self.assertEqual(state["schema_version"], 2)
        self.assertEqual(state["self_host_scope"], scope)

        with self.assertRaisesRegex(StateError, "must be supplied"):
            self.store.bind_issue(run_id, issue_record())
        changed = dict(scope, recipe_sha256="6" * 64)
        with self.assertRaisesRegex(StateError, "immutable"):
            self.store.bind_issue(run_id, issue_record(), self_host=changed)
        changed_issue = issue_record()
        changed_issue["body"] += " Changed after approval."
        with self.assertRaisesRegex(StateError, "content"):
            self.store.bind_issue(run_id, changed_issue, self_host=scope)
        other_reference = dict(scope, issue="example/other#12")
        other_reference["issue_sha256"] = issue_digest(issue_record(), "a" * 40)
        other_run = self.store.create("a" * 40, self_host=other_reference)
        with self.assertRaisesRegex(StateError, "content"):
            self.store.bind_issue(other_run, issue_record(), self_host=other_reference)
        self.assertIsNone(self.store.load(run_id)["issue"])

        bound = self.store.bind_issue(run_id, issue_record(), self_host=scope)
        self.assertEqual(bound["issue"]["number"], 12)
        calls = []
        with self.assertRaisesRegex(StateError, "must be supplied"):
            self.store.run_stage(
                run_id,
                "analyze",
                lambda _state: calls.append("produce") or artifact_for("analyze"),
                lambda artifact, _state: review_for(artifact["stage"]),
            )
        self.assertEqual(calls, [])
        self.store.run_stage(
            run_id,
            "analyze",
            lambda _state: calls.append("produce") or artifact_for("analyze", "worker"),
            lambda artifact, _state: review_for(artifact["stage"], reviewer_session="reviewer"),
            self_host=scope,
        )
        passed = self.store.load(run_id)["stages"]["analyze"]
        self.assertEqual(passed["status"], "passed")
        attempts = passed["attempts"]
        with self.assertRaisesRegex(StateError, "immutable"):
            self.store.run_stage(
                run_id,
                "analyze",
                lambda _state: calls.append("second") or artifact_for("analyze"),
                lambda artifact, _state: review_for(artifact["stage"]),
                self_host=changed,
            )
        self.assertEqual(calls, ["produce"])
        self.assertEqual(self.store.load(run_id)["stages"]["analyze"]["attempts"], attempts)
        cached = self.store.run_stage(
            run_id,
            "analyze",
            lambda _state: calls.append("cached") or artifact_for("analyze"),
            lambda artifact, _state: review_for(artifact["stage"]),
            self_host=scope,
        )
        self.assertEqual(cached["stage"], "analyze")
        self.assertEqual(calls, ["produce"])

    def test_legacy_mixed_self_host_scope_is_readable_for_status_only(self):
        issue = issue_record()
        self.store.bind_issue(self.run_id, issue)
        legacy = self.store.load(self.run_id)
        legacy["schema_version"] = 2
        scope = self_host_record(issue, legacy["revision"])
        scope["paths"] = [
            "plugins/factory/factory/workflow.py",
            "tests/test_state.py",
        ]
        legacy["self_host_scope"] = scope
        with contextlib.closing(self.store._connect(self.run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.store._write_state(db, legacy)
            db.commit()

        reopened = Store(self.store.state_dir)
        status_state = reopened.load_status(self.run_id)
        stage_before = status_state["stages"]["analyze"]
        self.assertEqual(status_state["self_host_scope"], scope)
        self.assertEqual(stage_before["attempts"], 0)
        with self.assertRaisesRegex(
            StateError, "Execution and independent verification paths cannot share one grant"
        ):
            reopened.load(self.run_id)

        callbacks = []
        with self.assertRaisesRegex(
            StateError, "Execution and independent verification paths cannot share one grant"
        ):
            reopened.run_stage(
                self.run_id,
                "analyze",
                lambda _state: callbacks.append("producer") or artifact_for("analyze"),
                lambda _artifact, _state: callbacks.append("reviewer")
                or review_for("analyze"),
            )
        self.assertEqual(callbacks, [])
        self.assertEqual(
            reopened.load_status(self.run_id)["stages"]["analyze"], stage_before
        )

    def test_self_host_v2_rejects_malformed_version_types_and_scope_records(self):
        scope = self_host_record()
        run_id = self.store.create("a" * 40, self_host=scope)
        for version in ([], {}, 2.0, True):
            state = self.store.load(run_id)
            state["schema_version"] = version
            with self.subTest(version=version), self.assertRaisesRegex(
                StateError, "Unsupported run state schema version"
            ):
                self.store._validate_state(state, run_id)

        missing_field = dict(scope)
        missing_field.pop("repo_sha256")
        with self.assertRaises(StateError):
            self.store.create("a" * 40, self_host=missing_field)

    def test_positive_walkthrough_and_success_is_idempotent(self):
        initial = self.store.load(self.run_id)
        self.assertEqual(initial["revision"], "a" * 40)
        self.assertEqual(tuple(initial["stages"]), STAGES)
        self.assertTrue(self.store.run_dir(self.run_id).is_dir())

        for invalid in (
            {},
            {"number": 0, "url": "https://github.com/example/project/issues/0"},
            {"number": True, "url": "https://github.com/example/project/issues/1"},
            {"number": 1, "url": "http://github.com/example/project/issues/1"},
            {"number": 1, "url": "https://attacker.invalid/issues/1"},
            {"number": 1, "url": "https://github.com:443/example/project/issues/1"},
            {"number": 1, "url": "https://user@github.com/example/project/issues/1"},
            {"number": 2, "url": "https://github.com/example/project/issues/1"},
            {"number": 1, "url": "https://github.com/example/project/issues/1?tab=comments"},
            {"number": "1", "url": "https://github.com/example/project/issues/1"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(StateError):
                self.store.bind_issue(self.run_id, invalid)

        bound = self.store.bind_issue(self.run_id, issue_record())
        self.assertEqual(bound["issue"]["url"], "https://github.com/example/project/issues/12")
        self.assertEqual(
            self.store.bind_issue(self.run_id, issue_record())["issue"], bound["issue"]
        )

        for stage in STAGES:
            artifact = self.run_fixture_stage(stage)
            self.assertEqual(artifact["stage"], stage)
            self.assertEqual(self.store.get_artifact(self.run_id, stage), artifact)

        completed = self.store.load(self.run_id)
        self.assertEqual(set(completed["reviews"]), set(STAGES))
        self.assertEqual(set(completed["checks"]), set(STAGES))
        self.assertEqual(len(completed["evidence"]), len(STAGES))
        before = json.dumps(completed, sort_keys=True)
        result = self.store.run_stage(
            self.run_id,
            "analyze",
            lambda _state: self.fail("passed stage must not be re-executed"),
            lambda _artifact, _state: self.fail("passed stage must not be re-reviewed"),
        )
        self.assertEqual(result, self.store.get_artifact(self.run_id, "analyze"))
        self.assertEqual(json.dumps(self.store.load(self.run_id), sort_keys=True), before)
        self.assertEqual(self.store.bind_issue(self.run_id, issue_record()), completed)
        with self.assertRaises(StateError):
            self.store.bind_issue(self.run_id, issue_record(13))

    def test_operator_approval_is_optional_and_binds_exact_passed_chain(self):
        self.run_fixture_stage("analyze")
        self.assertEqual(
            self.store.operator_approval_status(self.store.load(self.run_id), "analyze"),
            "not_required",
        )
        self.assertEqual(self.store.get_artifact(self.run_id, "analyze")["stage"], "analyze")

        self.store.require_operator_approval(self.run_id, "analyze")
        pending = self.store.load(self.run_id)
        self.assertEqual(
            self.store.operator_approval_status(pending, "analyze"), "pending"
        )
        with self.assertRaisesRegex(StateError, "requires current operator approval"):
            self.store.get_artifact(self.run_id, "analyze")

        approved = self.store.approve_stage(self.run_id, "analyze")
        self.assertEqual(
            self.store.operator_approval_status(approved, "analyze"), "approved"
        )
        self.assertEqual(self.store.get_artifact(self.run_id, "analyze")["stage"], "analyze")

        approval = approved["operator_approvals"]["analyze"]
        approval["artifact_sha256"] = "f" * 64
        with contextlib.closing(self.store._connect(self.run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.store._write_state(db, approved)
            db.commit()
        self.assertEqual(
            self.store.operator_approval_status(self.store.load(self.run_id), "analyze"),
            "stale",
        )
        with self.assertRaisesRegex(StateError, "stale"):
            self.store.get_artifact(self.run_id, "analyze")

    def test_legacy_state_without_optional_approval_fields_remains_readable(self):
        state = self.store.load(self.run_id)
        state.pop("approval_requirements")
        state.pop("operator_approvals")
        self.store._validate_state(state, self.run_id)

    def test_missing_prerequisites_and_issue_gate_fail_closed_then_retry(self):
        called = []
        with self.assertRaises(StateError):
            self.store.run_stage(
                self.run_id,
                "graph",
                lambda _state: called.append("graph") or artifact_for("graph"),
                lambda artifact, _state: review_for(artifact["stage"]),
            )
        state = self.store.load(self.run_id)
        self.assertEqual(state["stages"]["graph"]["status"], "failed")
        self.assertIn("analyze", state["stages"]["graph"]["history"][0]["cause"]["message"])
        self.assertEqual(called, [])

        self.run_fixture_stage("analyze")
        self.run_fixture_stage("graph")
        with self.assertRaises(StateError):
            self.run_fixture_stage("requirements")
        state = self.store.load(self.run_id)
        self.assertEqual(state["stages"]["requirements"]["status"], "failed")
        self.assertIn("issue", state["stages"]["requirements"]["cause"]["message"])

        # A gate rejection does not count as entering requirements, so it can be recovered.
        self.store.bind_issue(self.run_id, issue_record())
        self.run_fixture_stage("requirements")
        attempts = self.store.load(self.run_id)["stages"]["requirements"]["history"]
        self.assertEqual([entry["status"] for entry in attempts], ["failed", "passed"])

    def test_review_veto_is_persisted_and_identical_artifact_cannot_pass(self):
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.run_fixture_stage("analyze", "BLOCK")
        state = self.store.load(self.run_id)
        self.assertEqual(state["stages"]["analyze"]["status"], "blocked")
        self.assertEqual(state["reviews"]["analyze"]["verdict"], "BLOCK")
        self.assertEqual(state["evidence"][0]["items"], ["reviewed analyze"])
        with self.assertRaises(BlockedArtifactReplayError):
            self.run_fixture_stage("analyze")
        history = self.store.load(self.run_id)["stages"]["analyze"]["history"]
        self.assertEqual([entry["status"] for entry in history], ["blocked", "failed"])

    def test_block_retry_requires_changed_artifact_and_records_regeneration(self):
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.run_fixture_stage("analyze", "BLOCK")

        def changed_artifact(_state):
            return {"stage": "analyze", "summary": "new evidence", "evidence_revision": 2}

        with self.assertRaises(RetryReasonRequiredError):
            self.store.run_stage(
                self.run_id,
                "analyze",
                changed_artifact,
                lambda _artifact, _state: review_for("analyze"),
            )
        self.store.run_stage(
            self.run_id,
            "analyze",
            changed_artifact,
            lambda _artifact, _state: review_for("analyze"),
            retry_reason="independent_evidence_added",
        )
        history = self.store.load(self.run_id)["stages"]["analyze"]["history"]
        self.assertEqual([entry["status"] for entry in history], ["blocked", "failed", "passed"])
        self.assertEqual(history[-1]["regeneration"]["reason_code"], "independent_evidence_added")
        self.assertEqual(history[-1]["regeneration"]["prior_block_attempt"], 1)

    def test_reopened_store_refuses_fourth_attempt_before_callbacks(self):
        self.assertEqual(MAX_STAGE_ATTEMPTS, 3)
        for attempt in range(1, MAX_STAGE_ATTEMPTS + 1):
            artifact = {
                "stage": "analyze",
                "summary": f"reviewed candidate {attempt}",
                "evidence_revision": attempt,
            }
            kwargs = (
                {"retry_reason": "independent_evidence_added"}
                if attempt > 1
                else {}
            )
            with self.subTest(attempt=attempt), self.assertRaisesRegex(
                StateError, "blocked by review"
            ):
                self.store.run_stage(
                    self.run_id,
                    "analyze",
                    lambda _state, value=artifact: value,
                    lambda _value, _state, number=attempt: review_for(
                        "analyze", "BLOCK", f"reviewer-attempt-{number}"
                    ),
                    **kwargs,
                )

        reopened = Store(self.store.state_dir)
        before = reopened.load(self.run_id)
        saved_stage = before["stages"]["analyze"]
        self.assertEqual(saved_stage["status"], "blocked")
        self.assertEqual(saved_stage["attempts"], MAX_STAGE_ATTEMPTS)
        self.assertEqual(
            [entry["status"] for entry in saved_stage["history"]],
            ["blocked"] * MAX_STAGE_ATTEMPTS,
        )
        self.assertEqual(
            [entry["attempt"] for entry in saved_stage["history"]],
            list(range(1, MAX_STAGE_ATTEMPTS + 1)),
        )

        callbacks = []
        with self.assertRaisesRegex(StateError, "exhausted its 3-attempt budget"):
            reopened.run_stage(
                self.run_id,
                "analyze",
                lambda _state: callbacks.append("producer") or artifact_for("analyze"),
                lambda _artifact, _state: callbacks.append("reviewer")
                or review_for("analyze"),
                retry_reason="independent_evidence_added",
            )

        after = reopened.load(self.run_id)
        self.assertEqual(callbacks, [])
        self.assertEqual(after["stages"]["analyze"], saved_stage)
        self.assertEqual(after["stages"]["analyze"]["attempts"], MAX_STAGE_ATTEMPTS)

    def test_block_replay_ignores_only_volatile_artifact_fields_and_checks_all_prior_blocks(self):
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: {"stage": "analyze", "summary": "A", "session_id": "first"},
                lambda _artifact, _state: review_for("analyze", "BLOCK"),
            )
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: {"stage": "analyze", "summary": "B"},
                lambda _artifact, _state: review_for("analyze", "BLOCK"),
                retry_reason="independent_evidence_added",
            )
        with self.assertRaises(BlockedArtifactReplayError):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: {"stage": "analyze", "summary": "A", "session_id": "new"},
                lambda _artifact, _state: review_for("analyze"),
                retry_reason="review_feedback_applied",
            )

    def test_review_pass_with_failed_check_is_rejected_without_review_metadata(self):
        with self.assertRaisesRegex(StateError, "failed deterministic checks"):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: artifact_for("analyze"),
                lambda _artifact, _state: {
                    "verdict": "PASS",
                    "evidence": ["reviewed"],
                    "session_id": "reviewer",
                    "checks": [{"passed": False}],
                },
            )

    def test_keyboard_interrupt_is_durably_recorded_then_resumed(self):
        with self.assertRaises(KeyboardInterrupt):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: (_ for _ in ()).throw(KeyboardInterrupt()),
                lambda _artifact, _state: review_for("analyze"),
            )
        interrupted = self.store.load(self.run_id)["stages"]["analyze"]
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["history"][-1]["cause_code"], "keyboard_interrupt")
        self.run_fixture_stage("analyze")
        self.assertEqual(
            [item["status"] for item in self.store.load(self.run_id)["stages"]["analyze"]["history"]],
            ["interrupted", "passed"],
        )

    def test_hard_worker_exit_leaves_durable_attempt_and_resume_records_interruption(self):
        run_dir = self.store.run_dir(self.run_id)
        script = (
            "import os, sys; from pathlib import Path; "
            "from factory.state import Store; "
            "store=Store(Path(sys.argv[1])); "
            "store.run_stage(sys.argv[2], 'analyze', "
            "lambda state: os._exit(23), "
            "lambda artifact,state: {'verdict':'PASS','evidence':['ok'],'session_id':'reviewer','checks':[]})"
        )
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.store.state_dir), self.run_id],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(child.returncode, 23)
        running = self.store.load(self.run_id)["stages"]["analyze"]
        self.assertEqual(running["status"], "running")
        self.run_fixture_stage("analyze")
        history = self.store.load(self.run_id)["stages"]["analyze"]["history"]
        self.assertEqual([item["status"] for item in history], ["interrupted", "passed"])
        self.assertEqual(history[0]["cause_code"], "orphaned_process")

    def test_graph_recheck_checkpoint_requires_owned_graph_review_context(self):
        self.run_fixture_stage("analyze")
        artifact = artifact_for("graph", "worker-graph")
        pending = {
            "run_id": self.run_id,
            "stage": "graph",
            "attempt": 1,
            "artifact_sha256": _digest(artifact),
            "registry_sha256": _digest([]),
            "ids": ["graph-check-1"],
            "excluded_session_sha256": [
                hashlib.sha256(b"malformed-review-session").hexdigest()
            ],
        }
        with self.assertRaisesRegex(StateError, "active graph review context"):
            self.store.checkpoint_graph_recheck(pending)

    def test_graph_recheck_orphan_survives_and_rejects_changed_candidate_or_registry(self):
        self.run_fixture_stage("analyze")
        script = (
            "import hashlib, os, sys; from pathlib import Path; "
            "from factory.state import Store, _digest; "
            "store=Store(Path(sys.argv[1])); run_id=sys.argv[2]; "
            "artifact={'stage':'graph','summary':'graph output','agent':{'session_id':'worker-graph'}}; "
            "pending={'run_id':run_id,'stage':'graph','attempt':1,"
            "'artifact_sha256':_digest(artifact),'registry_sha256':_digest([]),"
            "'ids':['graph-check-1'],'excluded_session_sha256':["
            "hashlib.sha256(b'malformed-review-session').hexdigest()]}; "
            "store.run_stage(run_id,'graph',lambda _state: artifact,"
            "lambda _artifact,_state: (store.checkpoint_graph_recheck(pending),os._exit(23)))"
        )
        child = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.store.state_dir), self.run_id],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(child.returncode, 23, child.stderr)
        orphaned_state = self.store.load(self.run_id)
        self.assertEqual(orphaned_state["stages"]["graph"]["status"], "running")
        initial_pending = Store.pending_graph_recheck(orphaned_state)
        self.assertEqual(initial_pending["attempt"], 1)
        self.assertEqual(initial_pending["ids"], ["graph-check-1"])

        malformed_state = json.loads(json.dumps(orphaned_state))
        malformed_state["stages"]["graph"]["history"][0]["graph_recheck_pending"][
            "attempt"
        ] = 2
        with self.assertRaisesRegex(StateError, "checkpoint identity"):
            self.store._validate_state(malformed_state, self.run_id)

        changed_artifact = artifact_for("graph", "worker-graph")
        changed_artifact["summary"] = "changed graph output"

        def changed_candidate_review(artifact, callback_state):
            saved = Store.pending_graph_recheck(callback_state)
            rebound = dict(
                saved,
                attempt=callback_state["stages"]["graph"]["attempts"] + 1,
                artifact_sha256=_digest(artifact),
            )
            self.store.checkpoint_graph_recheck(rebound)
            return review_for("graph")

        with self.assertRaisesRegex(StateError, "changed its bound identity"):
            self.store.run_stage(
                self.run_id,
                "graph",
                lambda _state: changed_artifact,
                changed_candidate_review,
            )

        original_artifact = artifact_for("graph", "worker-graph")

        def changed_registry_review(_artifact, callback_state):
            saved = Store.pending_graph_recheck(callback_state)
            rebound = dict(
                saved,
                attempt=callback_state["stages"]["graph"]["attempts"] + 1,
                registry_sha256="f" * 64,
            )
            self.store.checkpoint_graph_recheck(rebound)
            return review_for("graph")

        with self.assertRaisesRegex(StateError, "changed its bound identity"):
            self.store.run_stage(
                self.run_id,
                "graph",
                lambda _state: original_artifact,
                changed_registry_review,
            )
        latest = Store.pending_graph_recheck(self.store.load(self.run_id))
        self.assertEqual(latest, initial_pending)
        self.assertEqual(self.store.load(self.run_id)["stages"]["graph"]["attempts"], 3)

    def test_tampered_artifact_is_rejected_on_load_and_direct_entry(self):
        self.run_fixture_stage("analyze")
        db_path = self.store.run_dir(self.run_id) / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                payload = json.loads(
                    db.execute("SELECT payload FROM state WHERE id = 1").fetchone()[0]
                )
                payload["stages"]["analyze"]["artifact"]["summary"] = "tampered"
                db.execute(
                    "UPDATE state SET payload = ? WHERE id = 1",
                    (
                        json.dumps(
                            payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ),
                )

        with self.assertRaisesRegex(StateError, "digest"):
            self.store.load(self.run_id)
        with self.assertRaisesRegex(StateError, "digest"):
            self.store.run_stage(
                self.run_id,
                "graph",
                lambda _state: artifact_for("graph"),
                lambda _artifact, _state: review_for("graph"),
            )

    def test_worker_and_review_sessions_must_differ(self):
        with self.assertRaisesRegex(StateError, "must differ"):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: artifact_for("analyze", "same-session"),
                lambda _artifact, _state: review_for("analyze", reviewer_session="same-session"),
            )
        state = self.store.load(self.run_id)
        self.assertEqual(state["stages"]["analyze"]["status"], "failed")
        self.assertIn("must differ", state["stages"]["analyze"]["cause"]["message"])

    def test_callbacks_receive_isolated_state_snapshots(self):
        self.store.bind_issue(self.run_id, issue_record())

        def produce(state):
            state["revision"] = "tampered"
            state["issue"]["title"] = "tampered"
            return artifact_for("analyze")

        def review(_artifact, state):
            self.assertEqual(state["revision"], "a" * 40)
            self.assertEqual(state["issue"]["title"], "Improve the checkout flow")
            return review_for("analyze")

        self.store.run_stage(self.run_id, "analyze", produce, review)
        self.assertEqual(self.store.load(self.run_id)["revision"], "a" * 40)

    def test_run_ids_are_windows_safe_and_validated_before_path_use(self):
        run_dir = self.store.run_dir(self.run_id)
        self.assertRegex(self.run_id, r"^[0-9a-f]{32}$")
        self.assertEqual(run_dir.name, self.run_id)
        for part in run_dir.parts[1:]:
            self.assertFalse(any(char in part for char in '<>:"\\|?*'))
            self.assertFalse(part.endswith((" ", ".")))
        for bad_id in ("../CON", "NUL", "A" * 32, "run\\name"):
            with self.subTest(bad_id=bad_id), self.assertRaises(StateError):
                self.store.run_dir(bad_id)
        with self.assertRaises(StateError):
            Store(Path("relative-state-directory"))
        with self.assertRaises(StateError):
            self.store.create("not-a-git-object")

    def test_concurrent_same_run_calls_execute_callbacks_once(self):
        started = threading.Event()
        release = threading.Event()
        callback_lock = threading.Lock()
        callback_count = 0
        results = []
        errors = []

        def produce(_state):
            nonlocal callback_count
            with callback_lock:
                callback_count += 1
            started.set()
            if not release.wait(5):
                raise TimeoutError("test callback release timed out")
            return artifact_for("analyze", "worker-analyze")

        def invoke():
            try:
                results.append(
                    self.store.run_stage(
                        self.run_id,
                        "analyze",
                        produce,
                        lambda _artifact, _state: review_for("analyze"),
                    )
                )
            except Exception as exc:  # surfaced in the main test thread below
                errors.append(exc)

        first = threading.Thread(target=invoke)
        second = threading.Thread(target=invoke)
        first.start()
        self.assertTrue(started.wait(2))
        second.start()
        time.sleep(0.1)
        release.set()
        first.join(5)
        second.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(callback_count, 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])

    def test_sqlite_run_lock_is_released_after_worker_process_exit(self):
        db_path = self.store.run_dir(self.run_id) / "state.sqlite3"
        script = (
            "import os, sqlite3, sys; "
            "db=sqlite3.connect(sys.argv[1]); "
            "db.execute('BEGIN IMMEDIATE'); "
            "print('locked', flush=True); os._exit(23)"
        )
        child = subprocess.run(
            [sys.executable, "-c", script, str(db_path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(child.returncode, 23)
        self.assertEqual(child.stdout.strip(), "locked")
        self.run_fixture_stage("analyze")
        self.assertEqual(self.store.get_artifact(self.run_id, "analyze")["stage"], "analyze")


class SpecAcceptanceProjectionTests(unittest.TestCase):
    @staticmethod
    def values():
        requirements = {
            "requirements": [{"id": "REQ-001", "text": "private requirement text"}]
        }
        spec = {
            "recipe_digest": "a" * 64,
            "acceptance_mapping_status": "evaluated",
            "configured_acceptance_check_ids": ["acceptance-visible"],
            "criteria": [
                {
                    "id": "AC-001",
                    "requirement_id": "REQ-001",
                    "check_ids": ["acceptance-visible"],
                    "then": "private criterion text",
                }
            ],
        }
        return requirements, spec

    def test_projection_contains_only_bounded_valid_ids_and_binding_state(self):
        requirements, spec = self.values()
        projection = spec_acceptance_mapping_projection(spec, requirements)
        self.assertEqual(
            projection,
            {
                "mapping_status": "evaluated",
                "plan_status": "bound",
                "recipe_digest": "a" * 64,
                "plan_sha256": _digest(
                    {
                        "recipe_digest": "a" * 64,
                        "acceptance_check_ids": ["acceptance-visible"],
                        "requirements": [
                            {
                                "requirement_id": "REQ-001",
                                "criterion_id": "AC-001",
                                "check_ids": ["acceptance-visible"],
                            }
                        ],
                    }
                ),
                "acceptance_check_ids": ["acceptance-visible"],
                "requirements": [
                    {
                        "requirement_id": "REQ-001",
                        "criterion_id": "AC-001",
                        "check_ids": ["acceptance-visible"],
                    }
                ],
                "unmapped_requirement_ids": [],
                "unmapped_criterion_ids": [],
            },
        )
        self.assertNotIn("private", str(projection))

    def test_projection_rejects_malformed_long_control_and_unissued_ids(self):
        requirements, spec = self.values()
        invalid_specs = []
        long_id = self.values()[1]
        long_id["configured_acceptance_check_ids"] = ["a" * 65]
        invalid_specs.append(long_id)
        control_id = self.values()[1]
        control_id["configured_acceptance_check_ids"] = ["valid\u0001id"]
        invalid_specs.append(control_id)
        unissued = self.values()[1]
        unissued["criteria"][0]["check_ids"] = ["other-check"]
        invalid_specs.append(unissued)
        malformed_requirement = {"requirements": [{"id": "REQ-00\n"}]}
        empty_evaluated = self.values()[1]
        empty_evaluated["configured_acceptance_check_ids"] = []
        empty_evaluated["criteria"][0]["check_ids"] = []
        for candidate in invalid_specs:
            with self.subTest(candidate=candidate):
                self.assertIsNone(
                    spec_acceptance_mapping_projection(candidate, requirements)
                )
        self.assertIsNone(
            spec_acceptance_mapping_projection(empty_evaluated, requirements)
        )
        self.assertIsNone(spec_acceptance_mapping_projection(spec, malformed_requirement))


if __name__ == "__main__":
    unittest.main()
