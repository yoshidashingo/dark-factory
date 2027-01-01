"""A --workspace run lets the implement worker read more pinned files within fixed bounds."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import test_implement_evidence_retry as retry
import test_worker_refusal as refusal
from factory import cli, queue_dispatch, workflow
from factory.agents import AgentError, AgentWireResponseContractError
from factory import state as state_module
from factory.state import StateError

_LATE = "zz_late.txt"
_LATE_TEXT = "LATE_CONTENT needle_term\n"


def _ask(*paths, terms=()):
    return {"summary": "read first", "edits": [], "read_paths": list(paths), "search_terms": list(terms)}


def _edit(content="Revision.\n", *, request_round=True, path="README.md"):
    response = refusal.WorkerRefusalTests.edit_response(path, content=content)
    if request_round:
        response.update({"read_paths": [], "search_terms": []})
    return response


class WorkspaceReadTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text
    calls = staticmethod(retry.ImplementEvidenceRetryTests.calls)

    def setUp(self):
        refusal.WorkerRefusalTests.setUp(self)

    def start(self, workers, reviews=(retry._PASS,), *, workspace=True, extra=None, dotenv=True):
        files = {f"m{number:02d}.txt": f"Synthetic note {number}.\n".encode() for number in range(12)}
        files[_LATE] = _LATE_TEXT.encode()
        if dotenv:
            files[".env"] = b"ENV_CANARY=1\n"
        files.update(extra or {})
        for name, content in files.items():
            (self.repo_root / name).write_bytes(content)
        self.git("add", "-f", ".")
        self.git("commit", "-qm", "synthetic files")
        self.revision = self.git_text("rev-parse", "HEAD")
        self.repo = refusal.Repository(self.repo_root)
        original = workflow.Factory.new_run
        with patch.object(
            workflow.Factory, "new_run", lambda factory: original(factory, workspace=workspace)
        ):
            factory, run_id = refusal.WorkerRefusalTests.factory(
                self, [refusal.WorkerRefusalTests.spec_response(), *workers]
            )
        factory.agents = retry._Agents(factory.agents.workers, list(reviews))
        factory.run_stage(run_id, "spec")
        return factory, run_id

    def history(self, factory, run_id):
        return factory.store.load(run_id)["stages"]["implement"]["history"]

    def test_requested_files_reach_the_worker_and_the_reviewer_and_are_recorded(self):
        factory, run_id = self.start([_ask(_LATE, terms=["needle_term"]), _edit()])
        factory.run_stage(run_id, "implement")

        first, second = self.calls(factory, "worker")
        [review] = self.calls(factory, "reviewer")
        self.assertNotIn(_LATE, retry._sources(first))
        self.assertIn("read_paths", first["schema"]["properties"])
        self.assertEqual(retry._sources(second)[_LATE]["content"], _LATE_TEXT)
        self.assertEqual(
            second["data"]["workspace"]["search_results"],
            [{"term": "needle_term", "matching_files": 1, "matches": [{"path": _LATE, "count": 1}]}],
        )
        self.assertEqual(second["data"]["workspace"]["read_rounds_left"], 2)
        self.assertEqual(retry._sources(review), retry._sources(second))
        self.assertIn("implementation worker read on request", review["instructions"])

        [entry] = self.history(factory, run_id)
        self.assertEqual(entry["workspace"]["rounds"], 1)
        self.assertEqual(entry["workspace"]["supplied_paths"], [_LATE])
        self.assertNotIn("LATE_CONTENT", json.dumps(factory.store.load(run_id)["stages"]["implement"]["history"]))
        shown = cli._safe_status(factory.status(run_id))
        self.assertEqual(shown["workspace"], {
            "max_read_rounds": 3, "max_added_bytes": 128_000, "max_fix_rounds": 2, "max_check_seconds": 300,
        })
        [attempt] = shown["stages"]["implement"]["history"]
        self.assertEqual(attempt["workspace"]["supplied_paths"], [_LATE])
        self.assertEqual(attempt["workspace"]["read_rounds"], 1)
        self.assertNotIn("LATE_CONTENT", json.dumps(shown))

    def test_a_run_without_the_option_is_unchanged(self):
        factory, run_id = self.start([_edit(request_round=False)], workspace=False)
        factory.run_stage(run_id, "implement")

        [worker] = self.calls(factory, "worker")
        self.assertIs(worker["schema"], workflow._IMPLEMENT_SCHEMA)
        self.assertNotIn("workspace", worker["data"])
        self.assertNotIn("read_paths", worker["instructions"])
        saved = factory.store.load(run_id)
        self.assertNotIn("workspace", saved)
        self.assertNotIn("workspace", saved["stages"]["implement"]["artifact"])
        self.assertNotIn("workspace", self.history(factory, run_id)[0])
        shown = cli._safe_status(factory.status(run_id))
        self.assertNotIn("workspace", shown)
        self.assertNotIn("workspace", shown["stages"]["implement"]["history"][0])

    def test_refused_requests_are_explained_and_never_sent(self):
        factory, run_id = self.start(
            [_ask(".env", "absent.txt", "../outside", "README.md", terms=["ENV_CANARY", "ab"]), _edit()]
        )
        factory.run_stage(run_id, "implement")

        second = self.calls(factory, "worker")[1]["data"]["workspace"]
        self.assertEqual(
            {row["path"]: row["reason"] for row in second["refused"]},
            {
                ".env": "sensitive_path",
                "absent.txt": "not_in_pinned_text_files",
                "../outside": "invalid_path",
                "README.md": "already_supplied",
            },
        )
        self.assertEqual(second["search_results"][0]["matches"], [])
        self.assertEqual(second["search_results"][1], {"term": "ab", "refused": "invalid_term"})
        for call in factory.agents.calls:
            self.assertNotIn("ENV_CANARY=1", json.dumps(call["data"]))
        self.assertEqual(self.history(factory, run_id)[0]["workspace"]["supplied_paths"], [])

    def test_a_secret_blob_is_refused_by_the_pinned_read(self):
        # The analysis already stops a run on such a file; the read itself refuses it as well.
        (self.repo_root / "leak.txt").write_text("-----BEGIN RSA " + "PRIVATE KEY-----\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "leak")
        revision = self.git_text("rev-parse", "HEAD")
        repo = refusal.Repository(self.repo_root)
        blob = self.git_text("rev-parse", f"{revision}:leak.txt")
        reason = workflow._workspace_refusal(
            repo, revision, {"leak.txt": {"path": "leak.txt", "blob": blob, "size": 32}}, [], "leak.txt"
        )
        self.assertEqual(reason, "secret_content")

    def test_rounds_are_bounded_and_the_last_call_only_accepts_edits(self):
        factory, run_id = self.start(
            [_ask("m08.txt"), _ask("m09.txt"), _ask("m10.txt"), _edit(request_round=False)]
        )
        factory.run_stage(run_id, "implement")

        calls = self.calls(factory, "worker")
        self.assertEqual(len(calls), 4)
        self.assertIs(calls[-1]["schema"], workflow._IMPLEMENT_SCHEMA)
        self.assertEqual(calls[-1]["data"]["workspace"]["read_rounds_left"], 0)
        self.assertIn("No further files can be requested", calls[-1]["instructions"])
        self.assertEqual(self.history(factory, run_id)[0]["workspace"]["rounds"], 3)

    def test_added_bytes_and_requests_per_round_are_bounded(self):
        big = {f"y{number}.txt": (f"{number}" * 60_000).encode() for number in (1, 2, 3)}
        names = ["y1.txt", "y2.txt", "y3.txt", *(f"m{number:02d}.txt" for number in range(6, 12))]
        factory, run_id = self.start([_ask(*names), _edit()], extra=big)
        factory.run_stage(run_id, "implement")

        second = self.calls(factory, "worker")[1]["data"]
        refused = {row["path"]: row["reason"] for row in second["workspace"]["refused"]}
        self.assertEqual(refused["y3.txt"], "byte_limit")
        self.assertEqual(refused["m11.txt"], "request_limit")
        record = self.history(factory, run_id)[0]["workspace"]
        self.assertNotIn("y3.txt", record["supplied_paths"])
        self.assertLessEqual(record["added_bytes"], state_module.MAX_WORKSPACE_ADDED_BYTES)
        self.assertNotIn("y3.txt", retry._sources(self.calls(factory, "reviewer")[0]))

    def test_a_retry_keeps_what_earlier_attempts_read(self):
        block = retry._block([], "requirement_mismatch")
        factory, run_id = self.start(
            [_ask(_LATE), _edit("First.\n"), _edit("Second.\n")], [block, retry._PASS]
        )
        factory.run_stage(run_id, "implement")

        calls = self.calls(factory, "worker")
        self.assertEqual(len(calls), 3)
        self.assertEqual(retry._sources(calls[2])[_LATE]["content"], _LATE_TEXT)
        self.assertEqual(
            [entry["workspace"]["supplied_paths"] for entry in self.history(factory, run_id)],
            [[_LATE], [_LATE]],
        )

    def test_a_failed_attempt_still_records_what_was_sent(self):
        factory, run_id = self.start([_ask(_LATE), RuntimeError("synthetic worker failure")])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")

        [entry] = self.history(factory, run_id)
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["workspace"]["supplied_paths"], [_LATE])
        [shown] = factory.status(run_id)["stages"]["implement"]["history"]
        self.assertEqual(shown["workspace"]["supplied_paths"], [_LATE])

    def test_a_reviewer_cannot_reuse_the_session_of_a_read_round(self):
        factory, run_id = self.start([_ask(_LATE), _edit()])
        respond = factory.agents.respond
        sessions = []

        def reuse(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if stage == "implement":
                sessions.append(metadata["session_id"])
                if role == "reviewer":
                    metadata = {"session_id": sessions[0]}
            return response, metadata

        factory.agents.respond = reuse
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        self.assertEqual(self.history(factory, run_id)[0]["status"], "failed")

    def reuse_worker_session(self, factory, worker_call, reviewer_call):
        """Make one implement review answer in the session of an earlier implement worker call."""
        respond = factory.agents.respond
        seen = {"worker": [], "reviewer": 0}

        def reuse(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if stage == "implement" and role == "worker":
                seen["worker"].append(metadata["session_id"])
            elif stage == "implement":
                seen["reviewer"] += 1
                if seen["reviewer"] == reviewer_call:
                    metadata = {"session_id": seen["worker"][worker_call]}
            return response, metadata

        factory.agents.respond = reuse

    def assert_reuse_refused(self, factory, run_id):
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        latest = self.history(factory, run_id)[-1]
        self.assertEqual(latest["status"], "failed")
        self.assertIn("Reviewer session identity was reused", latest["cause"]["message"])

    def test_a_later_attempt_cannot_be_reviewed_in_the_session_of_a_blocked_one(self):
        # Worker call 0 is the read round of the blocked attempt, call 1 its proposal.
        for worker_call in (0, 1):
            with self.subTest(worker_call=worker_call):
                self.setUp()
                factory, run_id = self.start(
                    [_ask(_LATE), _edit("First.\n"), _edit("Second.\n")],
                    [retry._block([], "requirement_mismatch"), retry._PASS],
                )
                self.reuse_worker_session(factory, worker_call, 2)
                self.assert_reuse_refused(factory, run_id)

    def test_a_file_request_round_cannot_answer_in_an_earlier_author_session(self):
        factory, run_id = self.start(
            [_ask(_LATE), _edit("First.\n"), _edit("Second.\n")],
            [
                retry._block([], "requirement_mismatch"),
                retry._request("zz_other.txt"),
                retry._PASS,
            ],
            extra={"zz_other.txt": b"OTHER_CONTENT\n"},
        )
        self.reuse_worker_session(factory, 0, 3)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")

        saved = factory.store.load(run_id)
        self.assertEqual(saved["stages"]["implement"]["history"][1]["status"], "blocked")
        [audit] = retry.ImplementEvidenceRetryTests.audits(factory, run_id)
        self.assertEqual(audit["retry_status"], "review_failed")

    def test_a_retry_cannot_be_reviewed_in_the_session_of_a_failed_read_round(self):
        factory, run_id = self.start(
            [_ask(_LATE), RuntimeError("synthetic worker failure"), _edit()]
        )
        self.reuse_worker_session(factory, 0, 1)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        self.assert_reuse_refused(factory, run_id)
        self.assertEqual(len(self.history(factory, run_id)), 2)

    def test_an_author_whose_answer_was_refused_cannot_review_a_retry(self):
        # The answer fails its schema, so the call fails after the session already exists.
        for name, workers in {"read round": [{"summary": "x"}], "proposal": [_ask(_LATE), {"summary": "x"}]}.items():
            with self.subTest(name):
                self.setUp()
                factory, run_id = self.start([*workers, _edit()])
                self.reuse_worker_session(factory, len(workers) - 1, 1)
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "implement")
                self.assertEqual(
                    len(self.history(factory, run_id)[0]["workspace"]["worker_session_sha256"]), len(workers)
                )
                self.assert_reuse_refused(factory, run_id)

    def test_an_author_named_only_by_a_failed_call_cannot_review_a_retry(self):
        digest = workflow._review_session_sha256("failed-author")
        wire = AgentWireResponseContractError("Codex response was not valid JSON", session_sha256=digest)
        observed, stopped = AgentError("Codex request timed out"), KeyboardInterrupt()
        observed.observed_session_sha256 = stopped.observed_session_sha256 = (digest,)
        refused = AgentError("Codex response exceeded the configured limit")
        refused.refused_block = {"session_id": "failed-author"}
        for name, error in {"wire": wire, "observed": observed, "interrupt": stopped, "block": refused}.items():
            with self.subTest(name):
                self.setUp()
                factory, run_id = self.start([_ask(_LATE), error, _edit()])
                respond = factory.agents.respond

                def reuse(stage, role, instructions, data, schema):
                    response, metadata = respond(stage, role, instructions, data, schema)
                    if stage == "implement" and role == "reviewer":
                        metadata = {"session_id": "failed-author"}
                    return response, metadata

                factory.agents.respond = reuse
                with self.assertRaises(KeyboardInterrupt if error is stopped else StateError):
                    factory.run_stage(run_id, "implement")
                self.assertIn(digest, self.history(factory, run_id)[0]["workspace"]["worker_session_sha256"])
                if error is not stopped:
                    self.assert_reuse_refused(factory, run_id)

    def test_a_retry_gets_the_files_that_a_review_was_given_on_request(self):
        # The selection is close to its byte limit; the requested file still fits in what is left.
        filler = {f"m{number:02d}.txt": (str(number % 10) * 31_000).encode() for number in range(12)}
        edits = [_edit("First.\n"), _edit("Second.\n"), _edit("Third.\n")]
        cases = {"worker read nothing": edits, "worker read a file": [_ask(_LATE), *edits]}
        for name, workers in cases.items():
            with self.subTest(name):
                self.setUp()
                factory, run_id = self.start(
                    workers,
                    [
                        retry._request("zz_other.txt"),
                        retry._block([], "requirement_mismatch"),
                        retry._PASS,
                        retry._PASS,
                    ],
                    extra={**filler, "zz_other.txt": b"x" * 4_000},
                )
                factory.run_stage(run_id, "implement")

                # What a review was recorded as given, the later attempts are given as well.
                replayed = retry._sources(self.calls(factory, "worker")[-1])
                audits = retry.ImplementEvidenceRetryTests.audits(factory, run_id)
                self.assertIn("zz_other.txt", audits[0]["supplied_paths"])
                for path in audits[0]["supplied_paths"]:
                    self.assertIsNotNone(replayed[path]["content"], path)

    def test_the_record_is_saved_before_each_send_and_after_each_answer(self):
        factory, run_id = self.start([_ask(_LATE), _edit()])
        respond = factory.agents.respond
        saved = []

        def watch(stage, role, instructions, data, schema):
            if stage == "implement":
                record = self.history(factory, run_id)[-1].get("workspace") or {}
                saved.append((record.get("supplied_paths"), len(record.get("worker_session_sha256", []))))
            return respond(stage, role, instructions, data, schema)

        factory.agents.respond = watch
        factory.run_stage(run_id, "implement")

        # Both worker calls, then the reviewer: a process that ends at any of them leaves this record.
        self.assertEqual(saved, [([], 0), ([_LATE], 1), ([_LATE], 2)])

    def test_every_request_beyond_the_limits_is_counted(self):
        paths = [f"absent{number}.txt" for number in range(20)]
        factory, run_id = self.start([_ask(*paths, terms=[f"term{n}" for n in range(7)]), _edit()])
        factory.run_stage(run_id, "implement")

        told = self.calls(factory, "worker")[1]["data"]["workspace"]
        self.assertEqual(told["over_request_limit"], {"read_paths": 12, "search_terms": 3})
        self.assertEqual(self.history(factory, run_id)[0]["workspace"]["refused"]["request_limit"], 15)

    def test_search_reads_only_eligible_paths_in_bounded_batches(self):
        _factory, _run_id = self.start([], extra={"other.txt": b"needle_term\n"})
        blob = self.git_text("rev-parse", f"{self.revision}:{_LATE}")
        metadata = {_LATE: {"path": _LATE, "blob": blob, "size": len(_LATE_TEXT)}}
        metadata.update({f"{'d' * 200}{number}.txt": {} for number in range(200)})
        original = workflow.sources.git_run
        batches = []

        def watch(root, *args, **kwargs):
            batches.append(args[args.index("--") + 1:])
            return original(root, *args, **kwargs)

        with patch.object(workflow.sources, "git_run", watch):
            result = workflow._workspace_search(self.repo, self.revision, metadata, "needle_term")

        self.assertEqual(result["matches"], [{"path": _LATE, "count": 1}])
        self.assertGreater(len(batches), 1)
        self.assertEqual(sorted(path for batch in batches for path in batch), sorted(metadata))
        self.assertTrue(all(sum(len(path) + 1 for path in batch) <= 16_000 for batch in batches))

    def test_search_reads_a_file_that_git_attributes_call_binary(self):
        _factory, _run_id = self.start([], extra={".gitattributes": f"{_LATE} binary\n".encode()})
        blob = self.git_text("rev-parse", f"{self.revision}:{_LATE}")
        metadata = {_LATE: {"path": _LATE, "blob": blob, "size": len(_LATE_TEXT)}}

        result = workflow._workspace_search(self.repo, self.revision, metadata, "needle_term")

        self.assertEqual(result["matches"], [{"path": _LATE, "count": 1}])

    def test_the_row_that_is_screened_is_the_one_that_was_added(self):
        # A path listed as left out gets its content in place, so its row is not the last one.
        omitted = {"path": _LATE, "content": None}
        other = {"path": "m00.txt", "content": "clean"}
        added = {"path": _LATE, "content": "-----BEGIN RSA " + "PRIVATE KEY-----\n"}
        _factory, _run_id = self.start([])
        with patch.object(workflow, "_workspace_refusal", return_value=None), patch.object(
            workflow, "_add_requested_sources", return_value=([added, other], [_LATE], [])
        ):
            view, accepted, refused = workflow._add_workspace_sources(
                self.repo, self.revision, {"files": []}, [omitted, other], [_LATE]
            )

        self.assertEqual((view, accepted), ([omitted, other], []))
        self.assertEqual(refused, [{"path": _LATE, "reason": "secret_content"}])

    def test_a_review_request_for_files_still_works_beside_what_the_worker_read(self):
        factory, run_id = self.start(
            [_ask(_LATE), _edit()], [retry._request("zz_other.txt"), retry._PASS],
            extra={"zz_other.txt": b"OTHER_CONTENT\n"},
        )
        factory.run_stage(run_id, "implement")

        first, second = self.calls(factory, "reviewer")
        self.assertEqual(list(retry._sources(second)), [*retry._sources(first), "zz_other.txt"])
        self.assertEqual(retry._sources(second)["zz_other.txt"]["content"], "OTHER_CONTENT\n")

    def test_the_option_cannot_be_added_to_a_saved_run(self):
        factory, run_id = self.start([], workspace=False)
        calls = len(factory.agents.calls)
        error = io.StringIO()
        with redirect_stderr(error), redirect_stdout(io.StringIO()):
            code = cli.main(
                ["stage", "implement", "--repo", str(self.repo_root), "--run", run_id,
                 "--workspace", "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: factory,
            )
        self.assertNotEqual(code, 0)
        diagnostic = json.loads(error.getvalue())
        self.assertEqual(diagnostic["reason_code"], "workspace_not_chosen_at_creation")
        self.assertEqual(len(factory.agents.calls), calls)
        saved = factory.store.load(run_id)
        self.assertNotIn("workspace", saved)
        self.assertEqual(saved["stages"]["implement"]["history"], [])

    def test_queue_saves_the_choice_in_a_form_that_older_dispatchers_refuse(self):
        plain = queue_dispatch._config(self.repo, "requirements", None, None, ())
        chosen = queue_dispatch._config(self.repo, "requirements", None, None, (), workspace=True)
        self.assertNotIn("workspace", plain)
        self.assertIs(chosen["workspace"], True)
        # Earlier dispatchers run only version 1 and would ignore the unknown key.
        self.assertEqual((plain["version"], chosen["version"]), (1, 2))
        self.assertTrue(queue_dispatch._binding_matches(plain, self.repo))
        self.assertTrue(queue_dispatch._binding_matches(chosen, self.repo))
        self.assertFalse(queue_dispatch._binding_matches({**plain, "version": 2}, self.repo))
        args = cli.build_parser().parse_args(
            ["queue", "add", "--repo", ".", "--issue", "o/r#1", "--workspace"]
        )
        self.assertTrue(args.workspace)


if __name__ == "__main__":
    unittest.main()
