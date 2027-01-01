import contextlib
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import agents, cli, preview, runtime_profile
from factory import state as state_module
from factory.state import (
    BlockedArtifactReplayError,
    RetryReasonRequiredError,
    MAX_STAGE_ATTEMPTS,
    MAX_SPEC_REPAIR_FINDINGS,
    STAGES,
    StageOwnershipLostError,
    SPEC_REPAIR_GAP_KINDS,
    StateError,
    Store,
    _build_blocked_spec_mapping_projection,
    _digest,
    normalize_spec_repair_findings,
    spec_acceptance_mapping_projection,
    safe_spec_repair_context,
    spec_repair_context,
)
from factory import risk
from factory.clarification import MAX_REQUIREMENTS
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


class _LeaseClock:
    """A clock that only the test moves; the heartbeat waits on it instead of on real time."""

    def __init__(self, start=1_800_000_000.0):
        self.now = start
        self.changed = threading.Condition()
        self.waiting = False
        self.heartbeats = []

    def heartbeat(self, *arguments):
        heartbeat = _REAL_LEASE_HEARTBEAT(*arguments)
        heartbeat.stopped = _ClockEvent(self)
        self.heartbeats.append(heartbeat)
        return heartbeat

    def installed(self):
        """Replace only the clock and the wait; the lease and heartbeat durations stay real."""
        stack = contextlib.ExitStack()
        fake_time = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic, sleep=time.sleep)
        stack.enter_context(patch.object(state_module, "time", fake_time))
        stack.enter_context(patch.object(state_module, "_LeaseHeartbeat", self.heartbeat))
        return stack

    def settle(self):
        """Return once the heartbeat has finished its work and waits for the next interval."""
        with self.changed:
            if not self.changed.wait_for(lambda: self.waiting, timeout=10):
                raise AssertionError("the heartbeat did not return to its wait")

    def advance(self, seconds):
        self.settle()
        with self.changed:
            self.now += seconds
            self.waiting = False
            self.changed.notify_all()
        self.settle()


class _ClockEvent:
    def __init__(self, clock):
        self.clock = clock
        self.is_set = False

    def set(self):
        with self.clock.changed:
            self.is_set = True
            self.clock.changed.notify_all()

    def wait(self, timeout):
        clock = self.clock
        with clock.changed:
            due = clock.now + timeout
            while not self.is_set and clock.now < due:
                clock.waiting = True
                clock.changed.notify_all()
                clock.changed.wait()
            clock.waiting = False
            return self.is_set


_REAL_LEASE_HEARTBEAT = state_module._LeaseHeartbeat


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

    def test_resume_after_interruptions_keeps_the_attempt_limit_and_approvals(self):
        self.run_fixture_stage("analyze")
        self.store.require_operator_approval(self.run_id, "analyze")
        never = lambda *_arguments: self.fail("a refused stage must not call a model")
        with self.assertRaisesRegex(StateError, "requires current operator approval"):
            self.store.run_stage(self.run_id, "graph", never, never)
        approval = self.store.approve_stage(self.run_id, "analyze")["operator_approvals"]

        # The refusal above used attempt 1. Attempt 2 ends without any cleanup.
        script = (
            "import os, sys; from pathlib import Path; from factory.state import Store; "
            "Store(Path(sys.argv[1])).run_stage(sys.argv[2], 'graph', lambda _state: os._exit(23), None.__eq__)"
        )
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.store.state_dir), self.run_id],
            capture_output=True, timeout=30, check=False,
        )
        self.assertEqual(child.returncode, 23, child.stderr)
        reopened = Store(self.store.state_dir)
        with self.assertRaises(KeyboardInterrupt):
            reopened.run_stage(
                self.run_id, "graph", lambda _state: (_ for _ in ()).throw(KeyboardInterrupt()), never
            )
        resumed = Store(self.store.state_dir)
        with self.assertRaisesRegex(StateError, "exhausted its 3-attempt budget"):
            resumed.run_stage(self.run_id, "graph", never, never)

        state = resumed.load(self.run_id)
        graph = state["stages"]["graph"]
        self.assertEqual(
            [(item["attempt"], item["status"]) for item in graph["history"]],
            [(1, "failed"), (2, "interrupted"), (3, "interrupted")],
        )
        self.assertEqual(state["operator_approvals"], approval)
        self.assertEqual(resumed.operator_approval_status(state, "analyze"), "approved")

    def test_resume_after_interruption_still_needs_the_missing_approval(self):
        self.run_fixture_stage("analyze")
        with self.assertRaises(KeyboardInterrupt):
            self.store.run_stage(
                self.run_id, "graph", lambda _state: (_ for _ in ()).throw(KeyboardInterrupt()), dict
            )
        self.store.require_operator_approval(self.run_id, "analyze")
        never = lambda *_arguments: self.fail("a refused stage must not call a model")
        with self.assertRaisesRegex(StateError, "requires current operator approval"):
            Store(self.store.state_dir).run_stage(self.run_id, "graph", never, never)
        self.store.approve_stage(self.run_id, "analyze")
        self.run_fixture_stage("graph")
        self.assertEqual(self.store.load(self.run_id)["stages"]["graph"]["attempts"], 3)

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

    def _active_lease(self):
        return self.store.load(self.run_id)["stages"]["analyze"]["active_lease"]

    def _wait_for(self, condition, message):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.005)

    def test_lease_renewal_continues_past_a_transient_failure_and_then_stops(self):
        renewals = []
        real_renew = self.store._renew_attempt

        def renew(*arguments):
            renewals.append("failed" if not renewals else "renewed")
            if len(renewals) == 1:
                raise sqlite3.OperationalError("database is locked")
            real_renew(*arguments)

        def produce(_state):
            initial = self._active_lease()["expires_at_ms"]
            self._wait_for(lambda: renewals.count("renewed") >= 3, "lease was not renewed")
            # The failure is visible while the call still runs.
            history = self.store.load(self.run_id)["stages"]["analyze"]["history"]
            self.assertEqual(history[-1]["lease_renewal_failures"], 1)
            self.assertGreater(self._active_lease()["expires_at_ms"], initial)
            return artifact_for("analyze", "worker-analyze")

        with patch("factory.state._STAGE_HEARTBEAT_SECONDS", 0.01), patch.object(
            self.store, "_renew_attempt", side_effect=renew
        ):
            self.store.run_stage(
                self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze")
            )
            settled = len(renewals)
            time.sleep(0.1)
        self.assertEqual(len(renewals), settled)
        record = Store(self.store.state_dir).load(self.run_id)["stages"]["analyze"]
        self.assertEqual(record["status"], "passed")
        self.assertEqual(record["history"][-1]["lease_renewal_failures"], 1)
        with patch("factory.state._MAX_RENEWAL_FAILURES", 0), self.assertRaisesRegex(StateError, "renewal record"):
            Store(self.store.state_dir).load(self.run_id)

    def test_a_run_with_the_longest_call_limit_can_be_read_again(self):
        def save(seconds):
            run_id = self.store.create("a" * 40)
            record = runtime_profile.make_call_record(
                stage="analyze", role="worker", requested_timeout_seconds=seconds, effective_timeout_seconds=seconds,
                elapsed_ms=1, outcome="completed", executor_version="0.162.1",
                executor_version_source="codex --version",
            )
            self.store.run_stage(
                run_id, "analyze", lambda _state: artifact_for("analyze", "worker-analyze"),
                lambda _a, _s: review_for("analyze"), runtime_provider=lambda: [record],
            )
            return run_id

        shown = cli._safe_status(Store(self.store.state_dir).load(save(7_200)))
        runtime = shown["stages"]["analyze"]["history"][-1]["runtime"]
        self.assertEqual(runtime[0]["effective"]["timeout_seconds"], 7_200)
        with patch.object(runtime_profile, "MAX_TIMEOUT_SECONDS", 7_201):
            run_id = save(7_201)
        with self.assertRaisesRegex(StateError, "Runtime history is invalid"):
            Store(self.store.state_dir).load(run_id)

    def test_stage_outlives_its_initial_lease_through_several_renewals(self):
        lease_ms = state_module._STAGE_LEASE_SECONDS * 1_000
        interval = state_module._STAGE_HEARTBEAT_SECONDS
        self.assertEqual((lease_ms, interval), (180_000, 30))
        for ending in ("passed", "failed", "timeout"):
            with self.subTest(ending=ending):
                run_id = self.store.create("a" * 40)
                clock = _LeaseClock()
                expiries = []

                def lease():
                    return self.store.load(run_id)["stages"]["analyze"]["active_lease"]

                def produce(_state):
                    initial = lease()["expires_at_ms"]
                    self.assertEqual(initial, int(clock.now * 1_000) + lease_ms)
                    # The longest time one model call may take.
                    for _ in range(agents.MAX_TIMEOUT // interval):
                        clock.advance(interval)
                        current = lease()
                        self.assertEqual(current["expires_at_ms"], int(clock.now * 1_000) + lease_ms)
                        expiries.append(current["expires_at_ms"])
                    self.assertGreater(clock.now * 1_000, initial)
                    if ending == "failed":
                        raise RuntimeError("synthetic failure")
                    if ending == "timeout":
                        raise agents.AgentTimeoutError("synthetic timeout")
                    return artifact_for("analyze", "worker-analyze")

                arguments = (run_id, "analyze", produce, lambda _a, _s: review_for("analyze"))
                with clock.installed():
                    if ending == "passed":
                        self.store.run_stage(*arguments)
                    else:
                        with self.assertRaises(StateError):
                            self.store.run_stage(*arguments)
                self.assertEqual(len(set(expiries)), 240)
                self.assertFalse(clock.heartbeats[0].thread.is_alive())
                record = self.store.load(run_id)["stages"]["analyze"]
                self.assertEqual(record["status"], "passed" if ending == "passed" else "failed")
                self.assertNotIn("active_lease", record)
                self.assertNotIn("lease_renewal_failures", record["history"][-1])
                self.assertEqual(record["attempts"], 1)

    @unittest.skipUnless(
        os.environ.get("FACTORY_TEST_SOAK_SECONDS"),
        "set FACTORY_TEST_SOAK_SECONDS to 181 through 1800 for the real-time lease check",
    )
    def test_real_time_worker_outlives_its_initial_lease(self):
        seconds = int(os.environ["FACTORY_TEST_SOAK_SECONDS"])
        lease = state_module._STAGE_LEASE_SECONDS
        self.assertTrue(lease < seconds <= 1_800, "choose 181 through 1800 seconds")
        margins = []
        real_renew = self.store._renew_attempt

        def renew(*arguments):
            before = self._active_lease()["expires_at_ms"]
            real_renew(*arguments)
            margins.append(before / 1_000 - time.time())

        def produce(_state):
            # A real child process stands in for the model CLI; no model is called.
            # The limit is the chosen duration plus a minute, so that the worker can
            # start, finish, and save its result.
            code, output, _error = agents._run_bounded(
                [sys.executable, "-c", "import sys, time; time.sleep(float(sys.argv[1])); print('done')", str(seconds)],
                cwd=Path(self.tempdir.name), environment=os.environ.copy(), request=b"",
                timeout_seconds=seconds + 60,
            )
            self.assertEqual((code, output.strip()), (0, b"done"))
            return artifact_for("analyze", "worker-analyze")

        started = time.monotonic()
        with patch.object(self.store, "_renew_attempt", side_effect=renew), patch.object(
            agents, "MAX_TIMEOUT", seconds + 60
        ):
            self.store.run_stage(self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze"))
        elapsed = time.monotonic() - started
        record = self.store.load(self.run_id)["stages"]["analyze"]
        failures = record["history"][-1].get("lease_renewal_failures", 0)
        print(json.dumps({
            "check": "real_time_lease_soak", "worker_seconds": seconds, "elapsed_seconds": round(elapsed, 1),
            "initial_lease_seconds": lease, "renewals": len(margins), "renewal_failures": failures,
            "smallest_time_left_at_renewal_seconds": round(min(margins), 1), "status": record["status"],
        }))
        self.assertGreaterEqual(elapsed, seconds)
        self.assertEqual((record["status"], record["attempts"]), ("passed", 1))
        self.assertGreater(min(margins), 0, "a renewal came after the lease had expired")
        self.assertGreaterEqual(len(margins) + failures, seconds // state_module._STAGE_HEARTBEAT_SECONDS - 1)

    def test_lease_renewal_ends_after_stage_failure(self):
        renewals = []

        def produce(_state):
            self._wait_for(lambda: renewals, "lease was not renewed")
            raise TimeoutError("synthetic timeout")

        with patch("factory.state._STAGE_HEARTBEAT_SECONDS", 0.01), patch.object(
            self.store, "_renew_attempt", side_effect=lambda *_a: renewals.append(1)
        ):
            with self.assertRaises(StateError):
                self.store.run_stage(
                    self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze")
                )
            settled = len(renewals)
            time.sleep(0.1)
        self.assertEqual(len(renewals), settled)

    def _replace_owner(self):
        """Persist another owner's token, as a recovered second process would."""
        token = "f" * 32
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        with contextlib.closing(self.store._connect(self.run_id)) as db:
            state = self.store._read_state(db, self.run_id)
            record = state["stages"]["analyze"]
            record["active_lease"].update(token=token, token_sha256=digest)
            record["history"][-1]["token_sha256"] = digest
            self.store._write_state(db, state)
            db.commit()
        return digest

    def test_attempt_that_lost_ownership_cannot_review_or_save(self):
        renewals = []
        real_renew = self.store._renew_attempt
        replacement = []

        def renew(*arguments):
            renewals.append(1)
            real_renew(*arguments)

        def produce(_state):
            replacement.append(self._replace_owner())
            self._wait_for(lambda: renewals, "lease renewal was not attempted")
            time.sleep(0.1)
            return artifact_for("analyze", "worker-analyze")

        with patch("factory.state._STAGE_HEARTBEAT_SECONDS", 0.02), patch.object(
            self.store, "_renew_attempt", side_effect=renew
        ), self.assertRaises(StageOwnershipLostError):
            self.store.run_stage(
                self.run_id,
                "analyze",
                produce,
                lambda _a, _s: self.fail("a lost attempt must not start its review"),
            )
        # Renewal stops at the first ownership rejection instead of retrying.
        self.assertEqual(len(renewals), 1)
        record = self.store.load(self.run_id)["stages"]["analyze"]
        self.assertEqual(record["status"], "running")
        self.assertNotIn("artifact", record)
        self.assertEqual(record["history"][-1]["token_sha256"], replacement[0])

    def test_model_call_is_stopped_when_ownership_is_lost(self):
        with tempfile.TemporaryDirectory() as temporary:
            pid_path = Path(temporary) / "pid"

            def call(script):
                agents._run_bounded(
                    [sys.executable, "-c", script, str(pid_path)], cwd=Path(temporary),
                    environment=os.environ.copy(), request=b"", timeout_seconds=60,
                )

            def produce(_state):
                self._replace_owner()
                with self.assertRaisesRegex(agents.AgentError, "stopped because the stage lost"):
                    call("import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(60)")
                # A retry inside the lost attempt must not start another call.
                pid = int(pid_path.read_text())
                pid_path.unlink()
                with self.assertRaisesRegex(agents.AgentError, "not started"):
                    call("import sys; open(sys.argv[1],'w').write('started')")
                self.assertFalse(pid_path.exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                raise RuntimeError("synthetic end of the lost attempt")

            started = time.monotonic()
            with patch("factory.state._STAGE_HEARTBEAT_SECONDS", 1), self.assertRaises(StageOwnershipLostError):
                self.store.run_stage(self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze"))
            self.assertLess(time.monotonic() - started, 20)
        self.assertIsNone(agents.STOP_REQUESTED.get())

    def test_preview_command_is_stopped_when_ownership_is_lost(self):
        def produce(_state):
            self._replace_owner()
            preview._bounded_process([sys.executable, "-c", "import time; time.sleep(60)"], timeout=60)

        started = time.monotonic()
        with patch("factory.state._STAGE_HEARTBEAT_SECONDS", 1), self.assertRaises(StageOwnershipLostError):
            self.store.run_stage(self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze"))
        self.assertLess(time.monotonic() - started, 20)

    def test_lost_ownership_does_not_hide_a_container_that_was_left_behind(self):
        def produce(_state):
            self._replace_owner()
            deployment = preview.PreviewDeployment.__new__(preview.PreviewDeployment)
            deployment._closed, deployment._start_attempted = False, True
            deployment._proxy = deployment._proxy_thread = None
            deployment.context, deployment._docker_host, deployment._environment = "local", "unix:///unused", {}
            deployment.container_id, deployment.container_name = "a" * 64, "factory-preview-left"
            with patch.object(deployment, "_docker", side_effect=preview.PreviewError("no answer")):
                try:
                    raise preview.PreviewStoppedError("synthetic stop", started=True)
                except preview.PreviewStoppedError as exc:
                    deployment.__exit__(type(exc), exc, exc.__traceback__)
                    raise

        with self.assertRaises(StageOwnershipLostError) as caught:
            self.store.run_stage(self.run_id, "analyze", produce, lambda _a, _s: review_for("analyze"))
        self.assertEqual(
            cli._preview_leftover(caught.exception),
            {"container": "factory-preview-left", "status": "unknown"},
        )

    def test_attempt_that_lost_ownership_during_review_cannot_save(self):
        def review(_artifact, _state):
            self._replace_owner()
            return review_for("analyze")

        with self.assertRaises(StageOwnershipLostError):
            self.store.run_stage(
                self.run_id,
                "analyze",
                lambda _state: artifact_for("analyze", "worker-analyze"),
                review,
            )
        state = self.store.load(self.run_id)
        self.assertNotIn("artifact", state["stages"]["analyze"])
        self.assertNotIn("analyze", state["reviews"])
        with self.assertRaises(StateError):
            self.store.get_artifact(self.run_id, "analyze")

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

    def test_spec_repair_findings_are_bounded_and_projection_bound(self):
        requirements = {
            "requirements": [
                {"id": "REQ-001", "text": "first"},
                {"id": "REQ-002", "text": "second"},
            ]
        }
        spec = {
            "recipe_digest": "a" * 64,
            "acceptance_mapping_status": "evaluated",
            "configured_acceptance_check_ids": ["acceptance-visible"],
            "criteria": [
                {
                    "id": f"AC-{number:03d}",
                    "requirement_id": "REQ-001",
                    "check_ids": ["acceptance-visible"],
                }
                for number in range(1, 9)
            ]
            + [
                {
                    "id": "AC-009",
                    "requirement_id": "REQ-002",
                    "check_ids": ["acceptance-visible"],
                }
            ],
        }
        projection = spec_acceptance_mapping_projection(spec, requirements)
        self.assertIsNotNone(projection)
        self.assertEqual(MAX_SPEC_REPAIR_FINDINGS, 32)
        self.assertEqual(
            SPEC_REPAIR_GAP_KINDS,
            (
                "missing_scenario",
                "precondition_mismatch",
                "trigger_mismatch",
                "outcome_mismatch",
                "requirement_link_mismatch",
                "check_observation_mismatch",
            ),
        )
        findings = []
        for number in range(1, 9):
            for gap_kind in (
                "precondition_mismatch",
                "trigger_mismatch",
                "outcome_mismatch",
            ):
                findings.append(
                    {
                        "requirement_id": "REQ-001",
                        "criterion_id": f"AC-{number:03d}",
                        "check_id": None,
                        "gap_kind": gap_kind,
                    }
                )
            findings.append(
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": f"AC-{number:03d}",
                    "check_id": "acceptance-visible",
                    "gap_kind": "check_observation_mismatch",
                }
            )
        self.assertEqual(len(findings), MAX_SPEC_REPAIR_FINDINGS)
        self.assertEqual(normalize_spec_repair_findings(findings, projection), findings)
        link_mismatch = {
            "requirement_id": "REQ-001",
            "criterion_id": "AC-001",
            "check_id": None,
            "gap_kind": "requirement_link_mismatch",
        }
        self.assertEqual(
            normalize_spec_repair_findings([link_mismatch], projection), [link_mismatch]
        )
        self.assertEqual(
            normalize_spec_repair_findings(
                [{**link_mismatch, "requirement_id": "REQ-002"}], projection
            ),
            [],
        )
        self.assertEqual(
            normalize_spec_repair_findings(
                findings
                + [
                    {
                        "requirement_id": "REQ-002",
                        "criterion_id": None,
                        "check_id": None,
                        "gap_kind": "missing_scenario",
                    }
                ],
                projection,
            ),
            [],
        )

    def test_spec_repair_findings_reject_mixed_invalid_rows_and_bad_relationships(self):
        requirements, spec = self.values()
        projection = spec_acceptance_mapping_projection(spec, requirements)
        valid = {
            "requirement_id": "REQ-001",
            "criterion_id": "AC-001",
            "check_id": None,
            "gap_kind": "outcome_mismatch",
        }
        malformed = [
            {**valid, "criterion_id": "AC-002"},
            {**valid, "check_id": "not-configured"},
            {**valid, "gap_kind": "unknown"},
            {**valid, "extra": "private text"},
            {**valid, "requirement_id": True},
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": None,
                "gap_kind": "missing_scenario",
            },
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": None,
                "gap_kind": "check_observation_mismatch",
            },
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": "acceptance-visible",
                "gap_kind": "trigger_mismatch",
            },
        ]
        for invalid in malformed:
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    normalize_spec_repair_findings([valid, invalid], projection), []
                )
        self.assertEqual(normalize_spec_repair_findings([valid, valid], projection), [])
        self.assertEqual(normalize_spec_repair_findings([], projection), [])
        self.assertEqual(
            normalize_spec_repair_findings([valid] * (MAX_SPEC_REPAIR_FINDINGS + 1), projection),
            [],
        )
        unhashable_checks = json.loads(json.dumps(projection))
        unhashable_checks["acceptance_check_ids"] = [[]]
        self.assertEqual(normalize_spec_repair_findings([valid], unhashable_checks), [])
        unhashable_row = json.loads(json.dumps(projection))
        unhashable_row["requirements"][0]["check_ids"] = [[]]
        self.assertEqual(normalize_spec_repair_findings([valid], unhashable_row), [])

    def test_spec_repair_context_binds_findings_and_all_source_digests(self):
        requirements, spec = self.values()
        artifact_sha256 = _digest(spec)
        checks = [
            {"id": "stable_acceptance_ids", "passed": True},
            {"id": "acceptance_test_mapping", "passed": True},
            {"id": "coverage:REQ-001", "passed": True},
        ]
        projection = _build_blocked_spec_mapping_projection(
            spec,
            requirements,
            checks,
            attempt=2,
            artifact_digest=artifact_sha256,
        )
        self.assertIsNotNone(projection)
        findings = [
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": "acceptance-visible",
                "gap_kind": "check_observation_mismatch",
            }
        ]
        normalized = normalize_spec_repair_findings(findings, projection)
        entry = {
            "status": "blocked",
            "attempt": 2,
            "reviewer_verdict": "BLOCK",
            "checks_verdict": "PASS",
            "stop_source": "reviewer_only",
            "reason_code": "requirement_mismatch",
            "failed_check_ids": [],
            "artifact_sha256": artifact_sha256,
            "review_sha256": "b" * 64,
            "spec_mapping_projection": projection,
            "spec_repair_findings": normalized,
        }
        entry["spec_repair_binding"] = {
            "attempt": 2,
            "artifact_sha256": artifact_sha256,
            "review_sha256": "b" * 64,
            "recipe_digest": projection["recipe_digest"],
            "plan_sha256": projection["plan_sha256"],
            "projection_sha256": projection["projection_sha256"],
            "findings_sha256": _digest(normalized),
        }
        context = spec_repair_context(entry)
        self.assertEqual(context["attempt"], 2)
        self.assertEqual(context["artifact_sha256"], artifact_sha256)
        self.assertEqual(context["review_sha256"], "b" * 64)
        self.assertEqual(context["findings"][0]["mapped_check_ids"], ["acceptance-visible"])
        self.assertEqual(safe_spec_repair_context(context, 2), context)
        self.assertIsNone(safe_spec_repair_context(context, 1))
        self.assertIsNone(
            safe_spec_repair_context({**context, "untrusted_text": "fixture"}, 2)
        )

        changed_finding = json.loads(json.dumps(entry))
        changed_finding["spec_repair_findings"][0]["gap_kind"] = "outcome_mismatch"
        with self.assertRaisesRegex(StateError, "findings do not match"):
            spec_repair_context(changed_finding)
        missing_binding = json.loads(json.dumps(entry))
        missing_binding.pop("spec_repair_binding")
        with self.assertRaisesRegex(StateError, "incomplete"):
            spec_repair_context(missing_binding)
        changed_review = json.loads(json.dumps(entry))
        changed_review["review_sha256"] = "c" * 64
        with self.assertRaisesRegex(StateError, "binding is invalid"):
            spec_repair_context(changed_review)

        invalid_review_metadata = (
            ("status", "failed"),
            ("reviewer_verdict", "PASS"),
            ("checks_verdict", "BLOCK"),
            ("stop_source", "reviewer_and_checks"),
            ("reason_code", "other"),
            ("failed_check_ids", ["coverage:REQ-001"]),
        )
        for key, value in invalid_review_metadata:
            with self.subTest(key=key):
                changed = {**entry, key: value}
                with self.assertRaisesRegex(StateError, "source attempt is invalid"):
                    spec_repair_context(changed)


class SpecRepairStatePersistenceTests(unittest.TestCase):
    def test_blocked_review_and_history_retain_a_bound_context(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "state")
            run_id = store.create("a" * 40)
            store.run_stage(
                run_id,
                "analyze",
                lambda _state: artifact_for("analyze", "worker-analyze"),
                lambda _artifact, _state: review_for("analyze", reviewer_session="review-analyze"),
            )
            store.run_stage(
                run_id,
                "graph",
                lambda _state: artifact_for("graph", "worker-graph"),
                lambda _artifact, _state: review_for("graph", reviewer_session="review-graph"),
            )
            store.bind_issue(run_id, issue_record())
            requirements = {
                "stage": "requirements",
                "requirements": [{"id": "REQ-001", "text": "fixture requirement"}],
            }
            store.run_stage(
                run_id,
                "requirements",
                lambda _state: requirements,
                lambda _artifact, _state: review_for(
                    "requirements", reviewer_session="review-requirements"
                ),
            )

            def candidate(revision):
                return {
                    "stage": "spec",
                    "summary": f"fixture spec revision {revision}",
                    "recipe_digest": "a" * 64,
                    "acceptance_mapping_status": "evaluated",
                    "configured_acceptance_check_ids": ["acceptance-visible"],
                    "criteria": [
                        {
                            "id": "AC-001",
                            "requirement_id": "REQ-001",
                            "check_ids": ["acceptance-visible"],
                        }
                    ],
                }

            def blocked_review(_artifact, state):
                attempt = state["stages"]["spec"]["attempts"] + 1
                return {
                    "verdict": "BLOCK",
                    "reviewer_verdict": "BLOCK",
                    "checks_verdict": "PASS",
                    "stop_source": "reviewer_only",
                    "reason_code": "requirement_mismatch",
                    "feedback_ids": ["AC-001"],
                    "reviewer_feedback_ids": ["AC-001"],
                    "feedback_status": "identified",
                    "feedback_registry": [
                        {"id": "AC-001", "provenance": "candidate_acceptance"}
                    ],
                    "spec_repair_findings": [
                        {
                            "requirement_id": "REQ-001",
                            "criterion_id": "AC-001",
                            "check_id": None,
                            "gap_kind": "outcome_mismatch",
                        }
                    ],
                    "evidence": ["fixture reviewer evidence"],
                    "session_id": f"review-spec-{attempt}",
                    "checks": [
                        {"id": "stable_acceptance_ids", "passed": True},
                        {"id": "acceptance_test_mapping", "passed": True},
                        {"id": "coverage:REQ-001", "passed": True},
                    ],
                    "request_settings": {"model": "fixture-model", "effort": "standard"},
                }

            with self.assertRaisesRegex(StateError, "blocked by review"):
                store.run_stage(
                    run_id,
                    "spec",
                    lambda _state: candidate(1),
                    blocked_review,
                )
            with self.assertRaisesRegex(StateError, "blocked by review"):
                store.run_stage(
                    run_id,
                    "spec",
                    lambda _state: candidate(2),
                    blocked_review,
                    retry_reason="review_feedback_applied",
                )

            saved = Store(store.state_dir).load(run_id)
            history = saved["stages"]["spec"]["history"]
            self.assertEqual(len(history), 2)
            self.assertEqual(saved["reviews"]["spec"]["spec_repair_findings"], history[-1]["spec_repair_findings"])
            first_context = spec_repair_context(history[0])
            self.assertEqual(first_context["attempt"], 1)
            self.assertEqual(first_context["findings"][0]["mapped_check_ids"], ["acceptance-visible"])
            self.assertEqual(spec_repair_context(history[-1])["attempt"], 2)

            replaced_finding = json.loads(json.dumps(saved))
            replaced_finding["stages"]["spec"]["history"][0]["spec_repair_findings"][0][
                "gap_kind"
            ] = "trigger_mismatch"
            with self.assertRaisesRegex(StateError, "binding is invalid"):
                store._validate_state(replaced_finding, run_id)

            one_sided = json.loads(json.dumps(saved))
            one_sided["stages"]["spec"]["history"][-1].pop("spec_repair_binding")
            with self.assertRaisesRegex(StateError, "incomplete"):
                store._validate_state(one_sided, run_id)

            review_history_mismatch = json.loads(json.dumps(saved))
            review_history_mismatch["reviews"]["spec"].pop("spec_repair_findings")
            latest_entry = review_history_mismatch["stages"]["spec"]["history"][-1]
            changed_review_sha = _digest(review_history_mismatch["reviews"]["spec"])
            latest_entry["review_sha256"] = changed_review_sha
            latest_entry["spec_repair_binding"]["review_sha256"] = changed_review_sha
            with self.assertRaisesRegex(StateError, "inconsistent between review and history"):
                store._validate_state(review_history_mismatch, run_id)


class ScopeDiagnosticSafetyTests(unittest.TestCase):
    def diagnostic(self, **updates):
        return {
            "reason_code": "context_limit",
            "matched_count": 3,
            "omitted_count": 2,
            "omitted_paths": ["src/one.py", "src/two.py"],
        } | updates

    def test_invalid_types_and_counts_are_rejected(self):
        for update in (
            {"reason_code": []}, {"reason_code": "unexpected"},
            {"matched_count": True}, {"omitted_count": False},
            {"matched_count": -1}, {"omitted_count": -1},
            {"matched_count": 1}, {"omitted_count": 2.0},
            {"matched_count": 2**31}, {"omitted_paths": "src/file.py"},
            {"omitted_paths": ["src/a", "src/b", "src/c"]},
        ):
            with self.subTest(update=update):
                self.assertIsNone(state_module.bounded_scope_diagnostic(self.diagnostic(**update)))
        for value in (None, [], "secret", {}):
            self.assertIsNone(state_module.bounded_scope_diagnostic(value))

    def test_untrusted_fields_paths_and_grant_names_are_withheld(self):
        secret = "ghp_" + "A" * 32
        paths = [
            "src/ok.py", "../outside", "/absolute", "src/../file",
            "src/.env", "secrets/config", "src/" + secret,
            "src/line\nbreak", "src/CON.txt", "src/\u200bhidden",
            "src/file.py", "src/file.py", ".aws/config", ".docker/config.json",
            ".git/config", {"name": "other"},
        ]
        projected = state_module.bounded_scope_diagnostic(self.diagnostic(
            matched_count=20, omitted_count=15, omitted_paths=paths, extra=secret,
        ))
        self.assertEqual(projected["omitted_paths"], ["src/ok.py", "src/file.py"])
        self.assertEqual(set(projected), {"reason_code", "matched_count", "omitted_count", "omitted_paths"})
        self.assertNotIn(secret, json.dumps(projected))
        grant = state_module.bounded_scope_diagnostic(self.diagnostic(
            reason_code="grant_boundary", omitted_paths=["private/outside.py"],
        ))
        self.assertEqual(grant["omitted_paths"], [])
        self.assertEqual(grant["omitted_count"], 2)

    def test_limits_and_wrapped_errors_do_not_expose_details(self):
        class ScopeError(Exception):
            factory_failure_class = "issue_scope_incomplete"

        error = ScopeError("private raw error")
        error.scope_diagnostic = self.diagnostic(
            matched_count=30, omitted_count=25,
            omitted_paths=[f"src/file{i}.py" for i in range(25)],
        )
        wrapper = RuntimeError("untrusted detail")
        wrapper.__cause__ = error
        scope = state_module.scope_diagnostic_from_error(wrapper)
        self.assertEqual(len(scope["omitted_paths"]), 20)
        self.assertEqual(state_module._failure_class(wrapper), "issue_scope_incomplete")
        self.assertEqual(state_module._cause(wrapper), {
            "type": "IssueScopeIncompleteError", "message": "Issue file scope is incomplete",
        })
        error.scope_diagnostic["matched_count"] = True
        self.assertIsNone(state_module.scope_diagnostic_from_error(wrapper))
        self.assertEqual(state_module._failure_class(error), "unknown")
        self.assertEqual(state_module._cause(wrapper)["message"], "Issue file scope is incomplete")

    def test_record_attempt_rejects_noncanonical_or_wrong_stage_diagnostics(self):
        state = {"stages": {"requirements": {"attempts": 0, "history": []}}}
        for diagnostic in (
            self.diagnostic(extra="untrusted"),
            self.diagnostic(matched_count=True),
            self.diagnostic(omitted_paths=["../outside"]),
            self.diagnostic(reason_code="grant_boundary"),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaises(StateError):
                Store._record_attempt(state, "requirements", "failed", cause={"type": "test", "message": "test"},
                                      failure_class="issue_scope_incomplete", scope_diagnostic=diagnostic)
        with self.assertRaises(StateError):
            Store._record_attempt(state, "analyze", "failed", failure_class="issue_scope_incomplete",
                                  scope_diagnostic=self.diagnostic())

    def test_review_notes_keep_every_item_of_the_largest_review(self):
        # One evidence item per requirement, and an answer for each of 20 earlier IDs.
        items = [f"item {index}" for index in range(MAX_REQUIREMENTS + 20)]
        self.assertEqual(state_module._bounded_review_texts(items), items)

    def test_attempt_record_keeps_every_check_of_the_largest_verification(self):
        # 3 category, 40 coverage, 100 configured, 4 identity and 1 regression binding rows,
        # 98 regression reruns (a recipe also needs a static and a red_team check),
        # 10 business rules and 8 scoped identity rows.
        identifiers = [f"check-{index}" for index in range(3 + 40 + 100 + 4 + 1 + 98 + 10 + 8)]
        record = state_module._review_attempt_record({
            "verdict": "PASS", "reviewer_verdict": "PASS", "checks_verdict": "PASS",
            "stop_source": "none", "reason_code": "none", "reviewer_feedback_ids": [],
            "checks": [{"id": identifier, "passed": True} for identifier in identifiers],
        }, "verify")
        self.assertEqual(record["emitted_check_ids"], identifiers)


if __name__ == "__main__":
    unittest.main()
