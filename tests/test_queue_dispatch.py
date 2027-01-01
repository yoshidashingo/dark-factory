from __future__ import annotations

import contextlib
from contextlib import closing
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from factory import issue_intake as intake, queue_dispatch as queue, state
from factory.sources import Repository
from factory.state import StateError


class QueueDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.git("init")
        (self.root / "file").write_text("fixture")
        self.git("add", "file")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "initial")
        self.repo = Repository(self.root)
        self.store = intake.IssueIntakeStore(self.repo.state_dir)
        self.key = intake.canonical_repo_key(self.repo)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}).stdout

    def add(self, n, **kw):
        return queue.add(self.repo, f"example/repo#{n}", **kw)

    def claim(self, width=1):
        return queue._claim(self.store, self.repo, self.key, width, set())

    def test_dedup_binding_manual_isolation_and_rerun(self):
        first = self.add(1)
        self.assertEqual(self.add(1)["queue_id"], first["queue_id"])
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, through="spec")
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, rerun=True)
        self.assertIsNone(self.store.claim_next(parallel_width=1))
        with self.assertRaises(intake.IssueIntakeError):
            self.store.finish_queue_item(first["queue_id"], "a" * 32, succeeded=True)
        manual = self.store.enqueue(self.key, "example/repo#2", self.repo.revision)
        with self.assertRaises(intake.IssueIntakeError):
            self.add(2)
        self.assertEqual(self.store.claim_next(parallel_width=1)["queue_id"], manual["queue_id"])

    def test_live_lock_and_interruption_do_not_requeue(self):
        first = self.add(1)
        self.add(2)
        claim = self.claim()
        queue._reap_interrupted(self.store, self.key)
        self.assertIsNone(self.claim())
        claim["lock"].close()
        queue._reap_interrupted(self.store, self.key)
        rows = queue.list_items(self.repo)
        self.assertEqual(rows[0]["queue_id"], first["queue_id"])
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("held", "interrupted"))
        second = self.claim()
        self.assertEqual(second["issue"], "example/repo#2")
        second["lock"].close()

    def test_failure_does_not_starve_independent_work(self):
        self.add(1)
        self.add(2)
        calls = []
        def execute(repo, item, store, agent_runtime, agent_timeout):
            calls.append(item["issue"])
            if item["issue"].endswith("#1"):
                raise RuntimeError("untrusted diagnostic")
            queue._update(store, item, "done", "fixture_done")
        with patch.object(queue, "_execute", side_effect=execute):
            rows = queue.run(self.repo, allow_model_data=True, batch=2)
        self.assertEqual(calls, ["example/repo#1", "example/repo#2"])
        self.assertEqual([r["status"] for r in rows], ["queued", "done"])
        self.assertNotIn("untrusted diagnostic", json.dumps(rows))
        with patch.object(queue, "_execute", side_effect=RuntimeError()):
            queue.run(self.repo, allow_model_data=True, batch=2)
            rows = queue.run(self.repo, allow_model_data=True, batch=2)
            self.assertEqual(rows[0]["reason"], "attempt_limit")
            self.assertEqual(rows[0]["attempts"], 3)
        with patch.object(queue, "_execute") as execute:
            queue.run(self.repo, allow_model_data=True, batch=2)
            execute.assert_not_called()

    def test_timeout_reaches_the_adapter_and_is_checked_before_a_claim(self):
        from factory import cli
        entry = self.add(1)
        config = self.stored_config(entry["queue_id"])
        key = ("implement", "worker")
        for wrong in ([(key, 60), (key, 90)], [(key, 7201)], [(key, 29)]):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                queue.run(self.repo, allow_model_data=True, agent_timeout=wrong)
            row = queue.list_items(self.repo)[0]
            self.assertEqual((row["status"], row["attempts"]), ("queued", 0))
        limits = []

        def create(_consent, *, runtime, timeout_overrides):
            limits.append(timeout_overrides)
            raise RuntimeError("stop before any run")

        with patch.object(cli, "create_agents", side_effect=create):
            for option in (["--agent-timeout", "implement:worker=7200"], []):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(["queue", "run", "--repo", str(self.root), "--allow-model-data", *option])
                self.assertEqual(code, 0)
        self.assertEqual(limits, [{key: 7200}, {}])
        self.assertEqual(self.stored_config(entry["queue_id"]), config)

    def test_unknown_codex_effort_stops_before_an_entry_is_claimed(self):
        self.add(1)
        with patch.dict(os.environ, {"FACTORY_CODEX_EFFORT": "hgih"}), patch.object(queue, "_execute") as execute:
            with self.assertRaisesRegex(ValueError, "FACTORY_CODEX_EFFORT"):
                queue.run(self.repo, allow_model_data=True, agent_runtime="codex")
            row = queue.list_items(self.repo)[0]
            self.assertEqual((row["status"], row["attempts"]), ("queued", 0))
            execute.assert_not_called()
            # Claude Code calls do not read the Codex variable.
            queue.run(self.repo, allow_model_data=True, agent_runtime="claude-code")
            execute.assert_called_once()

    def stored_config(self, queue_id):
        with closing(self.store._connect()) as db:
            return db.execute("SELECT config FROM intake_dispatch WHERE queue_id=?", (queue_id,)).fetchone()[0]

    def legacy(self, queue_id):
        """Make an entry look as one saved before the auto_repair setting."""
        config = json.loads(self.stored_config(queue_id))
        del config["auto_repair"]
        with closing(self.store._connect()) as db:
            db.execute("UPDATE intake_dispatch SET config=? WHERE queue_id=?",
                       (queue._dump(config), queue_id))
            db.commit()

    def test_214_new_entries_save_the_choice_and_old_ones_still_match(self):
        entry = self.add(1)
        self.assertIs(json.loads(self.stored_config(entry["queue_id"]))["auto_repair"], True)
        opted_out = self.add(2, auto_repair=False)
        self.assertIs(json.loads(self.stored_config(opted_out["queue_id"]))["auto_repair"], False)
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, auto_repair=False)
        self.legacy(entry["queue_id"])
        for choice in (True, False):
            self.assertEqual(self.add(1, auto_repair=choice)["queue_id"], entry["queue_id"])
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, through="spec")
        with contextlib.redirect_stdout(io.StringIO()):
            from factory import cli
            code = cli.main(["queue", "add", "--repo", str(self.root), "--issue", "example/repo#3",
                             "--no-auto-repair"])
        self.assertEqual(code, 0)
        saved = queue.list_items(self.repo)[-1]["queue_id"]
        self.assertIs(json.loads(self.stored_config(saved))["auto_repair"], False)

    def run_entry(self, auto_repair, *, legacy=False):
        """Run one queued entry up to requirements and return what that stage was given."""
        from factory import cli

        entry = self.add(1, auto_repair=auto_repair)
        if legacy:
            self.legacy(entry["queue_id"])
        calls = []
        passed = {"status": "passed"}

        class Factory:
            def __init__(inner):
                inner.store = inner

            def load(inner, _run_id):
                return {"stages": {"analyze": passed, "graph": passed,
                                   "requirements": {"status": "pending"}}}

            def new_run(inner):
                return "run"

            def bind_issue(inner, *_args):
                return None

            def run_stage(inner, run_id, stage, **kwargs):
                calls.append((stage, kwargs))
                if stage == "requirements":
                    raise state.AutoRepairStopped(stage, "no_progress")

        claim = self.claim()
        self.addCleanup(claim["lock"].close)
        with patch.object(cli, "_factory", return_value=Factory()), \
                patch.object(cli, "_triage_bound_issue", return_value={}), \
                patch.object(cli, "_issue_triage_allows_work", return_value=True), \
                patch.object(queue, "_identity", return_value=True), \
                patch.object(state.Store, "operator_approval_status", return_value="not_required"):
            queue._execute(self.repo, claim, self.store)
        row = queue.list_items(self.repo)[0]
        self.assertEqual((row["status"], row["reason"]), ("held", "auto_repair_no_progress"))
        self.assertIn("review-notes", row["next_step"])
        return calls[-1]

    def test_214_a_queued_run_repairs_and_reports_a_stop(self):
        self.assertEqual(self.run_entry(True), ("requirements", {}))

    def test_214_a_queued_opt_out_is_passed_on(self):
        self.assertEqual(self.run_entry(False), ("requirements", {"auto_repair": False}))

    def test_214_an_entry_from_before_the_setting_is_not_repaired(self):
        self.assertEqual(self.run_entry(True, legacy=True), ("requirements", {"auto_repair": False}))

    def test_dependencies_wait_and_no_fake_completion(self):
        self.add(1)
        self.add(2, depends_on=["example/repo#1"])
        claim = self.claim()
        queue._update(self.store, claim, "done", "fixture_done")
        claim["lock"].close()
        self.assertIsNone(self.claim())
        self.assertEqual(queue.list_items(self.repo)[1]["reason"], "dependency_wait")
        with self.assertRaises(intake.IssueIntakeError):
            self.add(3, depends_on=["example/repo#3"])

    def test_cycles_include_discovered_dependencies_and_do_not_starve(self):
        first = self.add(1, depends_on=["example/repo#2"])
        self.add(2)
        self.add(3)
        with closing(self.store._connect()) as db:
            self.store._schema(db)
            db.execute("UPDATE intake_dispatch SET dependencies=? WHERE queue_id=?",
                       ('["example/repo#1"]', self.store.queue_items()[1]["queue_id"]))
            db.commit()
        claim = self.claim()
        self.assertEqual(claim["issue"], "example/repo#3")
        claim["lock"].close()
        rows = queue.list_items(self.repo)
        self.assertEqual([r["reason"] for r in rows[:2]], ["dependency_cycle", "dependency_cycle"])
        self.assertEqual(rows[0]["queue_id"], first["queue_id"])

    def test_corrected_generation_breaks_cycle(self):
        self.add(1, depends_on=["example/repo#2"])
        self.add(2, depends_on=["example/repo#1"])
        self.assertIsNone(self.claim())
        self.add(2, rerun=True)
        claim = self.claim()
        self.assertEqual(claim["issue"], "example/repo#2")
        self.assertEqual(claim["config"]["depends_on"], [])
        claim["lock"].close()

    def test_integrated_dependency_does_not_form_a_cycle(self):
        self.add(2)
        done = self.claim()
        queue._update(self.store, done, "done", "target_passed", run_id="a" * 32)
        done["lock"].close()
        self.add(1, depends_on=["example/repo#2"])
        self.add(2, rerun=True, depends_on=["example/repo#1"])

        def completed(db, repo, key, base, issue):
            return issue == "example/repo#2"

        with patch.object(queue, "_completed", completed):
            claim = self.claim()
            self.assertEqual(claim["issue"], "example/repo#1")
            claim["lock"].close()

    def test_person_can_replace_a_stopped_run_with_changed_inputs(self):
        recipe = self._recipe()
        entry = self.add(1, through="spec", recipe=recipe)
        confirmed = []

        def confirm(action, details):
            confirmed.append((action, details))

        with self.assertRaises(intake.IssueIntakeError):
            queue.abandon(self.repo, entry["queue_id"], confirm)  # queued
        claim = self.claim()
        queue._update(self.store, claim, "claimed", "running", run_id="a" * 32)
        with self.assertRaises(intake.IssueIntakeError):
            queue.abandon(self.repo, entry["queue_id"], confirm)  # its dispatcher is alive
        queue._update(self.store, claim, "held", "stage_blocked", run_id="a" * 32)
        claim["lock"].close()
        recipe.write_text('{"corrected":true}')
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, through="spec", recipe=recipe, rerun=True)
        self.assertEqual(confirmed, [])

        def refuse(action, details):
            raise RuntimeError("not confirmed")

        with self.assertRaises(RuntimeError):
            queue.abandon(self.repo, entry["queue_id"], refuse)
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, through="spec", recipe=recipe, rerun=True)

        def steal(action, details):
            with closing(self.store._connect()) as db:
                db.execute("UPDATE intake_dispatch SET reason='interrupted' WHERE queue_id=?", (entry["queue_id"],))
                db.commit()

        with self.assertRaises(intake.IssueIntakeError):
            queue.abandon(self.repo, entry["queue_id"], steal)
        self.assertEqual(queue.list_items(self.repo)[0]["reason"], "interrupted")

        lease = {"owner_pid": 7, "expires_at_ms": 10 ** 15}
        saved = {"stages": {"analyze": {"status": "running", "active_lease": lease}, "graph": {"status": "pending"}}}
        with patch.object(queue.Store, "load", return_value=saved):
            with self.assertRaisesRegex(intake.IssueIntakeError, "analyze of this run is executing"):
                queue.abandon(self.repo, entry["queue_id"], confirm)
            self.assertEqual(confirmed, [])
            lease["expires_at_ms"] = 1

            def resume(action, details):
                self.assertIn("analyze running (process 7, lease expired)", details)
                lease["expires_at_ms"] = 10 ** 15

            with self.assertRaises(intake.IssueIntakeError):
                queue.abandon(self.repo, entry["queue_id"], resume)
        rows = queue.abandon(self.repo, entry["queue_id"], confirm)
        self.assertEqual((rows[0]["status"], rows[0]["reason"], rows[0]["run_id"]), ("held", "abandoned", "a" * 32))
        self.assertIn("a" * 32, confirmed[0][1])
        with self.assertRaises(intake.IssueIntakeError):
            queue.reconcile(self.repo, entry["queue_id"])
        replacement = self.add(1, through="spec", recipe=recipe, rerun=True)
        self.assertNotEqual(replacement["queue_id"], entry["queue_id"])
        claim = self.claim()
        self.assertEqual((claim["queue_id"], claim["run_id"]), (replacement["queue_id"], None))
        claim["lock"].close()

    def test_no_stage_can_start_while_a_run_is_being_abandoned(self):
        entry = self.add(1)
        runs = queue.Store(self.repo.state_dir)
        run_id = runs.create(self.repo.revision)
        claim = self.claim()
        queue._update(self.store, claim, "held", "stage_failed", run_id=run_id)
        claim["lock"].close()
        load = queue.Store.load
        blocked = []

        def probe():
            try:
                with runs.hold_stage_admission(run_id):
                    blocked.append(False)
            except StateError:
                blocked.append(True)

        def checked_load(store, value):
            probe()
            return load(store, value)

        with patch.object(state, "_BUSY_TIMEOUT_MS", 50):
            # A stage that is being admitted right now stops the update.
            with runs.hold_stage_admission(run_id):
                with self.assertRaisesRegex(intake.IssueIntakeError, "is starting"):
                    queue.abandon(self.repo, entry["queue_id"], lambda *_: None)
            self.assertEqual(queue.list_items(self.repo)[0]["reason"], "stage_failed")
            with patch.object(queue.Store, "load", checked_load):
                rows = queue.abandon(self.repo, entry["queue_id"], lambda *_: None)
            self.assertEqual(rows[0]["reason"], "abandoned")
            # Free while the person decides, held for the last look, free again.
            probe()
        self.assertEqual(blocked, [False, True, False])

    def test_reconcile_checks_spec_recipe_and_independent_decision(self):
        from factory.workflow import _canonical_digest
        recipe = self._recipe()
        entry = self.add(1, through="spec", recipe=recipe)
        claim = self.claim()
        queue._update(self.store, claim, "held", "stage_blocked", run_id="a" * 32)
        claim["lock"].close()
        state = {"revision": self.repo.revision, "issue": {"repository": "example/repo", "number": 1}}
        state["issue_sha256"] = intake.canonical_sha256(state["issue"])
        decision = {"decision": "adopt", "status": "reviewed", "review_verdict": "PASS",
                    "review_decision": "adopt", "review_match": True, "input_sha256": "digest"}
        real_store = queue.Store
        class FakeStore:
            operator_approval_status = staticmethod(real_store.operator_approval_status)
            def __init__(inner, _): pass
            def load(inner, run): return state
            def get_artifact(inner, run, stage):
                return {"recipe_digest": digest}
        digest = "wrong"
        with patch.object(queue, "Store", FakeStore), \
             patch.object(intake.IssueIntakeStore, "latest_decision", return_value=decision), \
             patch.object(intake.IssueIntakeStore, "decision_input_snapshot",
                          return_value={"intake_input_sha256": "digest"}), \
             patch("factory.preview.load_recipe", return_value={}):
            with self.assertRaises(intake.IssueIntakeError):
                queue.reconcile(self.repo, entry["queue_id"])
            digest = _canonical_digest({})
            rows = queue.reconcile(self.repo, entry["queue_id"])
            self.assertEqual(rows[0]["status"], "done")

    def test_symlink_input_is_rejected(self):
        target = Path(self.tmp.name) / "fixture.json"
        target.write_text("{}")
        link = Path(self.tmp.name) / "link.json"
        link.symlink_to(target)
        with self.assertRaises(intake.IssueIntakeError):
            self.add(1, fixture=link)

    def test_limits_consent_and_stale_binding(self):
        self.add(1)
        for kwargs in ({}, {"allow_model_data": True, "batch": 0},
                       {"allow_model_data": True, "parallel_width": 65}):
            with self.assertRaises(intake.IssueIntakeError):
                queue.run(self.repo, **kwargs)
        (self.root / "file").write_text("new")
        self.git("add", "file")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "next")
        rows = queue.run(Repository(self.root), allow_model_data=True, batch=2)
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("failed", "binding_changed"))
        with self.assertRaises(intake.IssueIntakeError):
            self.add(2, max_attempts=0)

    def test_changed_recipe_and_fixture_are_rejected(self):
        fixture = Path(self.tmp.name) / "fixture.json"
        fixture.write_text("{}")
        self.add(1, fixture=fixture)
        fixture.write_text('{"changed":true}')
        rows = queue.run(self.repo, allow_model_data=True)
        self.assertEqual(rows[0]["reason"], "binding_changed")
        with self.assertRaises(intake.IssueIntakeError):
            queue.reconcile(self.repo, rows[0]["queue_id"])

    def test_completed_requires_verified_report_and_integrated_candidate(self):
        self.add(1, through="report", recipe=self._recipe())
        claim = self.claim()
        queue._update(self.store, claim, "done", "fixture_done", run_id="a" * 32)
        claim["lock"].close()
        class FakeStore:
            def __init__(inner, _): pass
            def load(inner, run):
                return {"revision": self.repo.revision,
                        "issue": {"repository": "example/repo", "number": 1}}
            def get_artifact(inner, run, stage):
                return {"commit": self.repo.revision}
        with closing(self.store._connect()) as db, patch.object(queue, "Store", FakeStore):
            self.assertTrue(queue._completed(db, self.repo, self.key, self.repo.revision, "example/repo#1"))
            self.assertFalse(queue._completed(db, self.repo, self.key, "f" * 40, "example/repo#1"))
            with patch.object(FakeStore, "get_artifact", side_effect=ValueError("invalid")):
                self.assertFalse(queue._completed(db, self.repo, self.key, self.repo.revision, "example/repo#1"))

    def _recipe(self):
        path = Path(self.tmp.name) / "recipe.json"
        path.write_text("{}")
        return path

    def test_legacy_expired_claim_does_not_block_dispatch(self):
        self.store.enqueue(self.key, "example/repo#9", self.repo.revision)
        self.store.claim_next(parallel_width=1, lease_seconds=1, now_ms=1)
        self.add(1)
        claim = self.claim()
        self.assertEqual(claim["issue"], "example/repo#1")
        claim["lock"].close()


if __name__ == "__main__":
    unittest.main()
