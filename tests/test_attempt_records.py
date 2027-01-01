"""#237: every BLOCK keeps what its reviewer said, and every attempt keeps which Factory ran it."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from factory import cli, improvements, state
from factory.state import STAGES, StateError
from factory.workflow import Factory

import test_workflow as base


_NOTE = "REVIEW_NOTE_CANARY_237 the synthetic finding is long enough to be compared."
_SECRET = "token: ghp_" + "a1B2" * 9
_REASONS = {"analyze": "analysis_evidence_mismatch", "report": "report_mismatch", "preview": "other"}


class Agents(base.FixtureAgents):
    """Block the first review of the given stages with a synthetic note."""

    note = _NOTE

    def respond(self, stage, role, instructions, data, schema):
        blocks = role == "reviewer" and stage in self.block_once and stage not in self.blocked
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if blocks:
            response.update(
                evidence=[self.note], reason_code=_REASONS.get(stage, "other"), feedback_ids=[])
        return response, metadata


class AttemptRecordTests(unittest.TestCase):
    setUp = base.WorkflowTests.setUp
    git = base.WorkflowTests.git
    git_text = base.WorkflowTests.git_text
    write_issue = base.WorkflowTests.write_issue

    def run_until(self, factory, last):
        """Run the stages before ``last`` and return the run."""
        run_id = factory.new_run()
        for stage in STAGES[:STAGES.index(last)]:
            self.advance(factory, run_id, stage)
        return run_id

    def advance(self, factory, run_id, stage, **kwargs):
        if stage == "requirements" and factory.store.load(run_id)["issue"] is None:
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            factory.triage_issue_intake(run_id)
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            return factory.run_stage(run_id, stage, **kwargs)

    def blocked(self, stage, note=_NOTE):
        agents = Agents(block_once={stage})
        agents.note = note
        factory = Factory(self.repo, agents, base.recipe())
        run_id = self.run_until(factory, stage)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.advance(factory, run_id, stage)
        return factory, run_id

    def cli_text(self, factory, command, run_id):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([command, "--repo", str(self.repo_root), "--run", run_id],
                            factory_factory=lambda *_args: factory)
        self.assertEqual(code, 0, stderr.getvalue())
        return stdout.getvalue()

    @staticmethod
    def sql(factory, run_id, statement):
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / state._DB_NAME)) as db, db:
            return db.execute(statement).fetchall()

    def rows(self, factory, run_id):
        return self.sql(factory, run_id, "SELECT * FROM attempt_factory_versions ORDER BY started_at_ms")

    def test_a_block_of_every_other_stage_is_readable_only_through_review_notes(self):
        for stage in ("analyze", "graph", "preview", "verify", "report"):
            with self.subTest(stage=stage):
                factory, run_id = self.blocked(stage)
                saved = factory.store.load(run_id)
                self.assertEqual(saved["stages"][stage]["history"][0]["status"], "blocked")
                [item] = json.loads(self.cli_text(factory, "review-notes", run_id))["attempts"]
                self.assertEqual((item["stage"], item["attempt"], item["available"]), (stage, 1, True))
                self.assertEqual(item["reviewer_notes"], [_NOTE])
                status = self.cli_text(factory, "status", run_id)
                for public in (json.dumps(saved), status):
                    self.assertNotIn("CANARY_237", public)
                self.assertTrue(improvements._copies_private_text(factory.store, saved, [_NOTE]))

    def test_a_secret_in_a_review_is_not_kept(self):
        factory, run_id = self.blocked("analyze", note=f"{_NOTE} {_SECRET}")
        database = factory.store.run_dir(run_id) / state._DB_NAME
        self.assertNotIn(b"ghp_", database.read_bytes())
        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual((item["available"], item["reviewer_notes"]), (False, []))
        # The store screens each text again, whatever the workflow passed on.
        record = state._review_notes_record(
            run_id=run_id, revision="0" * 40, stage="verify", attempt=1, artifact_sha256="0" * 64,
            review_sha256="0" * 64, artifact={}, notes={"notes": [_NOTE, _SECRET]})
        self.assertEqual(record["notes"], [_NOTE])

    def test_a_graph_recheck_block_keeps_its_answers(self):
        class RecheckAgents(Agents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "graph" and role == "reviewer":
                    response["feedback_ids"] = ["graph_revision"]
                    if "rechecked_feedback" in schema["properties"]:
                        response.update(verdict="BLOCK", reason_code="other", rechecked_feedback=[
                            {"id": "graph_revision", "disposition": "unresolved", "evidence": _NOTE}])
                return response, metadata

        factory = Factory(self.repo, RecheckAgents(), base.recipe())
        run_id = self.run_until(factory, "graph")
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")
        [item] = factory.store.review_notes_report(run_id)
        self.assertIn(f"graph_revision unresolved: {_NOTE}", item["reviewer_notes"])
        self.assertNotIn("CANARY_237", json.dumps(factory.store.load(run_id)))

    def test_a_deterministic_block_has_no_reviewer_text(self):
        factory = Factory(self.repo, Agents(), base.recipe())
        run_id = factory.new_run()
        failed = [{"id": "synthetic", "passed": False, "detail": "synthetic"}]
        with patch.object(factory, "_stage_checks", return_value=failed), \
                self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "analyze")
        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual((item["available"], item["reviewer_notes"]), (False, []))

    def test_attempts_keep_the_factory_version_and_source_digest(self):
        package = Path(state.__file__).parent
        version = json.loads((package.parent / "plugin.json").read_text())["version"]
        digest = state._digest({
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in package.glob("*.py")})
        factory, run_id = self.blocked("analyze")
        entry = factory.store.load(run_id)["stages"]["analyze"]["history"][0]
        self.assertEqual(
            self.rows(factory, run_id), [("analyze", 1, entry["started_at_ms"], version, digest)])
        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual((item["factory_version"], item["factory_source_sha256"]), (version, digest))
        self.assertNotIn(digest, json.dumps(factory.store.load(run_id)))

    def test_failed_interrupted_and_unstartable_attempts_have_a_version(self):
        for error, status in ((ValueError("synthetic"), "failed"), (KeyboardInterrupt(), "interrupted")):
            with self.subTest(status=status):
                factory = Factory(self.repo, Agents(), base.recipe())
                run_id = factory.new_run()
                with patch.object(factory, "_produce", side_effect=error), \
                        self.assertRaises((StateError, KeyboardInterrupt)):
                    factory.run_stage(run_id, "analyze")
                self.assertEqual(
                    factory.store.load(run_id)["stages"]["analyze"]["history"][0]["status"], status)
                self.assertEqual([row[:2] for row in self.rows(factory, run_id)], [("analyze", 1)])
        factory = Factory(self.repo, Agents(), base.recipe())
        run_id = factory.new_run()
        with self.assertRaises(StateError):  # the earlier stage has not passed
            factory.store.run_stage(run_id, "graph", dict, lambda *_args: {})
        # Such an attempt never started, so neither record has a start time.
        self.assertNotIn("started_at_ms", factory.store.load(run_id)["stages"]["graph"]["history"][0])
        self.assertEqual([row[:3] for row in self.rows(factory, run_id)], [("graph", 1, None)])

    def test_a_version_that_cannot_be_read_or_saved_does_not_stop_the_stage(self):
        state._factory_version.cache_clear()
        self.addCleanup(state._factory_version.cache_clear)
        factory = Factory(self.repo, Agents(), base.recipe())
        run_id = factory.new_run()
        with patch.object(state.Path, "glob", side_effect=OSError), \
                patch.object(state.json, "loads", side_effect=ValueError):
            self.assertEqual(state._factory_version(), ("unknown", "unknown"))
        factory.run_stage(run_id, "analyze")
        self.assertEqual(self.rows(factory, run_id)[0][3:], ("unknown", "unknown"))
        with patch.object(state, "_factory_version", side_effect=RuntimeError):
            factory.run_stage(run_id, "graph")
        self.assertEqual(factory.store.load(run_id)["stages"]["graph"]["status"], "passed")
        self.assertEqual(len(self.rows(factory, run_id)), 1)

    def test_an_attempt_without_its_own_version_row_is_unknown(self):
        factory, run_id = self.blocked("analyze")
        for statement in (
            # An older version reused the number of an attempt that a clarification took back.
            "UPDATE attempt_factory_versions SET started_at_ms = started_at_ms - 1",
            "DROP TABLE attempt_factory_versions",  # as saved by an earlier version
        ):
            self.sql(factory, run_id, statement)
            [item] = factory.store.review_notes_report(run_id)
            self.assertEqual((item["factory_version"], item["factory_source_sha256"]), ("unknown",) * 2)
            self.assertTrue(item["available"])

    def test_the_report_of_a_run_with_a_block_has_no_reviewer_text(self):
        factory, run_id = self.blocked("verify")
        produce = factory._produce

        def changed(*args, **kwargs):  # an unchanged candidate would be refused
            artifact = produce(*args, **kwargs)
            artifact["checks"][0]["detail"] = "Synthetic second run."
            return artifact

        with patch.object(factory, "_produce", changed):
            self.advance(factory, run_id, "verify", retry_reason="environment_recovered")
        self.advance(factory, run_id, "report")
        report = factory.store.load(run_id)["stages"]["report"]["artifact"]
        self.assertNotIn("CANARY_237", json.dumps(report))
        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual((item["stage"], item["reviewer_notes"]), ("verify", [_NOTE]))


if __name__ == "__main__":
    unittest.main()
