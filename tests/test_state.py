import contextlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from factory.state import STAGES, StateError, Store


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


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.store = Store(Path(self.tempdir.name) / "state")
        self.run_id = self.store.create("a" * 40)

    def run_fixture_stage(self, stage, verdict="PASS"):
        worker = f"worker-{stage}"
        return self.store.run_stage(
            self.run_id,
            stage,
            lambda _state: artifact_for(stage, worker),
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

    def test_review_veto_is_persisted_and_retryable(self):
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.run_fixture_stage("analyze", "BLOCK")
        state = self.store.load(self.run_id)
        self.assertEqual(state["stages"]["analyze"]["status"], "blocked")
        self.assertEqual(state["reviews"]["analyze"]["verdict"], "BLOCK")
        self.assertEqual(state["evidence"][0]["items"], ["reviewed analyze"])
        with self.assertRaises(StateError):
            self.run_fixture_stage("graph")

        self.run_fixture_stage("analyze")
        self.assertEqual(self.store.get_artifact(self.run_id, "analyze")["stage"], "analyze")
        history = self.store.load(self.run_id)["stages"]["analyze"]["history"]
        self.assertEqual([entry["status"] for entry in history], ["blocked", "passed"])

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


if __name__ == "__main__":
    unittest.main()
