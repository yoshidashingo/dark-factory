"""An implement review that misses unchanged pinned files gets them once, additively."""

from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import patch

from factory import cli, queue_dispatch, workflow
from factory import state as state_module
from factory.state import StateError

import test_worker_refusal as refusal
from test_workflow import skips_premise_check, stops_at_a_block


_LATE = "zz_late.txt"
_LATER = "zz_later.txt"
_PREFIX = "evidence_retry_audit_json:"
_PASS = {"verdict": "PASS", "evidence": ["The candidate meets REQ-001."], "reason_code": "none", "feedback_ids": []}


def _block(feedback_ids, reason_code="insufficient_context"):
    return {
        "verdict": "BLOCK",
        "evidence": ["REQ-001 cannot be judged from the visible files."],
        "reason_code": reason_code,
        "feedback_ids": feedback_ids,
    }


def _request(*paths, extra=(), reason_code="insufficient_context"):
    """Answer with a BLOCK that asks for ``paths`` by the IDs the host issued."""

    def answer(data):
        ids = {item["path"]: item["id"] for item in data["prerequisites"]["available_source_evidence"]}
        return _block([ids[path] for path in paths] + list(extra), reason_code)

    return answer


def _sources(call):
    data = call["data"]
    rows = data["source_files"] if "source_files" in data else data["prerequisites"]["pinned_source_files"]
    return {row["path"]: row for row in rows}


class _Agents(refusal._QueueAgents):
    def __init__(self, workers, reviews):
        super().__init__(workers)
        self.reviews = list(reviews)

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage != "implement" or role != "reviewer":
            return response, metadata
        response = self.reviews.pop(0)
        if callable(response):
            response = response(data)
        if "prior_block_resolution" in schema["properties"]:
            obligation = data["prior_block_obligation"]
            cleared = response["verdict"] == "PASS"
            response = {
                **response,
                "prior_block_resolution": {
                    "reason_code": obligation["reason_code"],
                    "disposition": "resolved" if cleared else "unresolved",
                    "evidence": "Checked against the current candidate.",
                    "feedback": [
                        {"id": item, "disposition": "cleared" if cleared else "confirmed", "evidence": "Checked."}
                        for item in obligation["feedback_ids"]
                    ],
                },
            }
        return response, metadata


class ImplementEvidenceRetryTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text

    def setUp(self):
        skips_premise_check(self)
        refusal.WorkerRefusalTests.setUp(self)
        self.extra: dict[str, bytes] = {}

    def start(self, reviews, *, attempts=1):
        files = {f"m{number:02d}.txt": f"Synthetic note {number}.\n".encode() for number in range(12)}
        files[_LATE] = b"LATE_CONTENT\n"
        files[_LATER] = b"LATER_CONTENT\n"
        files.update(self.extra)
        for name, content in files.items():
            (self.repo_root / name).write_bytes(content)
        self.git("add", ".")
        self.git("commit", "-qm", "synthetic files")
        self.revision = self.git_text("rev-parse", "HEAD")
        self.repo = refusal.Repository(self.repo_root)
        factory, run_id = refusal.WorkerRefusalTests.factory(
            self,
            [refusal.WorkerRefusalTests.spec_response()]
            + [
                refusal.WorkerRefusalTests.edit_response(content=f"Revision {number}.\n")
                for number in range(attempts)
            ],
        )
        factory.agents = _Agents(factory.agents.workers, reviews)
        factory.run_stage(run_id, "spec")
        return factory, run_id

    @staticmethod
    def calls(factory, role):
        return [c for c in factory.agents.calls if c["stage"] == "implement" and c["role"] == role]

    @staticmethod
    def audits(factory, run_id):
        return [
            json.loads(item[len(_PREFIX):])
            for record in factory.store.load(run_id)["evidence"]
            if record["stage"] == "implement"
            for item in record["items"]
            if item.startswith(_PREFIX)
        ]

    def blocked(self, factory, run_id, **kwargs):
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement", **kwargs)
        return factory.store.load(run_id)["stages"]["implement"]

    def test_requested_files_are_added_to_one_follow_up_review(self):
        factory, run_id = self.start([_request(_LATE), _PASS])
        factory.run_stage(run_id, "implement")

        first, second = self.calls(factory, "reviewer")
        before, after = _sources(first), _sources(second)
        self.assertNotIn(_LATE, before)
        self.assertEqual(after[_LATE]["content"], "LATE_CONTENT\n")
        self.assertEqual(list(after), [*before, _LATE])
        self.assertEqual({path: after[path] for path in before}, before)
        self.assertNotIn("available_source_evidence", second["data"]["prerequisites"])

        [audit] = self.audits(factory, run_id)
        self.assertEqual(audit["requested_paths"], [_LATE])
        self.assertEqual(audit["supplied_paths"], [_LATE])
        self.assertEqual(audit["retry_status"], "reviewed")
        self.assertEqual(audit["initial"]["reason_code"], "insufficient_context")
        self.assertNotEqual(audit["initial"]["session_sha256"], audit["final"]["session_sha256"])
        state = factory.store.load(run_id)
        self.assertEqual(state["stages"]["implement"]["status"], "passed")
        self.assertEqual(state["reviews"]["implement"]["evidence_retry"], audit)
        self.assertNotIn("requested_evidence_ids", state["reviews"]["implement"])

    @stops_at_a_block
    def test_next_attempt_worker_and_reviewer_keep_the_supplied_files(self):
        factory, run_id = self.start(
            [_request(_LATE), _block([], "other"), _request(_LATER), _block([], "other"), _PASS], attempts=3
        )
        self.blocked(factory, run_id)
        self.blocked(factory, run_id, retry_reason="independent_evidence_added")
        factory.run_stage(run_id, "implement", retry_reason="independent_evidence_added")

        workers, reviewers = self.calls(factory, "worker"), self.calls(factory, "reviewer")
        self.assertNotIn(_LATE, _sources(workers[0]))
        for call in (workers[1], reviewers[2]):
            self.assertEqual(_sources(call)[_LATE]["content"], "LATE_CONTENT\n")
            self.assertNotIn(_LATER, _sources(call))
        # Files of both earlier attempts stay.
        for call in (workers[2], reviewers[4]):
            rows = _sources(call)
            self.assertEqual(list(rows)[-2:], [_LATE, _LATER])
            self.assertEqual(rows[_LATE]["content"], "LATE_CONTENT\n")
            self.assertEqual(rows[_LATER]["content"], "LATER_CONTENT\n")
        self.assertEqual(len(reviewers), 5)

    @stops_at_a_block
    def test_follow_up_block_leaves_no_request_ids_in_history(self):
        factory, run_id = self.start([_request(_LATE), _block([])])
        record = self.blocked(factory, run_id)
        self.assertEqual(record["history"][-1]["feedback_ids"], [])

    @stops_at_a_block
    def test_no_follow_up_for_other_reasons_or_invalid_requests(self):
        cases = (
            _request(_LATE, reason_code="other"),
            _request(_LATE, extra=["REQ-001"]),
            _request(_LATE, extra=["ev-unknown"]),
            _request(_LATE, extra=["not a valid id"]),
            _request(_LATE, _LATE),
            _block([]),
        )
        factory, run_id = self.start([cases[0]])
        for number, case in enumerate(cases):
            with self.subTest(number):
                if number:
                    factory, run_id = self.fresh(case)
                self.blocked(factory, run_id)
                self.assertEqual(len(self.calls(factory, "reviewer")), 1)
                self.assertEqual(self.audits(factory, run_id), [])

    def fresh(self, review):
        factory, run_id = refusal.WorkerRefusalTests.factory(
            self,
            [refusal.WorkerRefusalTests.spec_response(), refusal.WorkerRefusalTests.edit_response()],
        )
        factory.agents = _Agents(factory.agents.workers, [review])
        factory.run_stage(run_id, "spec")
        return factory, run_id

    @stops_at_a_block
    def test_no_follow_up_when_a_deterministic_check_fails(self):
        factory, run_id = self.start([_request(_LATE)])
        original = factory._stage_checks

        def failing(stage, artifact, state):
            checks = original(stage, artifact, state)
            if stage == "implement":
                checks = [{**checks[0], "passed": False}, *checks[1:]]
            return checks

        with patch.object(factory, "_stage_checks", side_effect=failing):
            self.blocked(factory, run_id)
        self.assertEqual(len(self.calls(factory, "reviewer")), 1)

    def test_unsafe_and_oversized_files_are_not_supplied(self):
        secret = "ghp_" + "a1B2" * 9
        self.extra = {
            "zz_binary.txt": b"a\0b",
            "zz_secret.txt": f"token = '{secret}'\n".encode(),
            "zz_huge.txt": b"x" * 255_990 + b"\n",
        }
        offered = []

        def request(data):
            offered.extend(item["path"] for item in data["prerequisites"]["available_source_evidence"])
            wanted = [path for path in ("zz_binary.txt", "zz_secret.txt", "zz_huge.txt") if path in offered]
            return _request(*wanted, _LATE)(data)

        factory, run_id = self.start([request, _PASS])
        factory.run_stage(run_id, "implement")

        first, second = self.calls(factory, "reviewer")
        after = _sources(second)
        self.assertEqual(after[_LATE]["content"], "LATE_CONTENT\n")
        self.assertIsNone(after["zz_huge.txt"]["content"])
        self.assertTrue(after["zz_huge.txt"]["omission_reason"])
        # Binary and secret files are never offered, so they cannot be requested.
        self.assertFalse({"zz_binary.txt", "zz_secret.txt"} & (set(offered) | set(after)))
        [omitted] = self.audits(factory, run_id)[0]["omitted"]
        self.assertEqual(omitted["path"], "zz_huge.txt")
        self.assertTrue(omitted["omission_reason"])
        self.assertNotIn(secret, json.dumps(second["data"]))
        self.assertLessEqual(
            len(workflow._json_text(second["data"]["prerequisites"]["pinned_source_files"]).encode()),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        self.assertEqual({path: after[path] for path in _sources(first)}, _sources(first))
        self.assertEqual(self.audits(factory, run_id)[0]["supplied_paths"], [_LATE])

    def review_at_high_risk(self, factory, run_id):
        """The risk band only selects the second review here."""
        state = factory.store.load(run_id)
        artifact = factory._implement(state, run_id)
        artifact = {**artifact, "change_risk": {**artifact["change_risk"], "band": "high"}}
        return factory._review("implement", artifact, state, run_id)

    def test_a_requested_file_with_no_room_for_a_row_is_still_reported(self):
        # Measure the selection, then fill the limit up to a margin that holds one small file.
        self.extra = {"m06.txt": b"x" * 200_000}
        factory, run_id = self.start([_PASS])
        factory.run_stage(run_id, "implement")
        [probe] = self.calls(factory, "reviewer")
        rows = probe["data"]["prerequisites"]["pinned_source_files"]
        room = workflow.MAX_SOURCE_CONTEXT_JSON_BYTES - len(workflow._json_text(rows).encode())
        row = {"path": _LATE, "blob": "0" * 40, "size": 13, "content": "LATE_CONTENT\n"}
        margin = len(workflow._json_text([row]).encode()) + 20
        self.extra = {"m06.txt": b"x" * (200_000 + room - margin)}

        factory, run_id = self.start([_request(_LATE, _LATER), _PASS])
        factory.run_stage(run_id, "implement")

        data = self.calls(factory, "reviewer")[1]["data"]["prerequisites"]
        paths = [row["path"] for row in data["pinned_source_files"]]
        self.assertIn(_LATE, paths)
        self.assertNotIn(_LATER, paths)
        self.assertLessEqual(
            len(workflow._json_text(data["pinned_source_files"]).encode()), workflow.MAX_SOURCE_CONTEXT_JSON_BYTES
        )
        [dropped] = data["omitted_requested_source_files"]
        self.assertEqual(dropped["path"], _LATER)
        self.assertTrue(dropped["omission_reason"])
        self.assertEqual(self.audits(factory, run_id)[0]["omitted"], [dropped])

    @stops_at_a_block
    def test_omission_reasons_are_recorded_when_nothing_is_supplied(self):
        self.extra = {"zz_huge.txt": b"x" * 255_990 + b"\n"}
        factory, run_id = self.start([_request("zz_huge.txt")])
        self.blocked(factory, run_id)

        self.assertEqual(len(self.calls(factory, "reviewer")), 1)
        [audit] = self.audits(factory, run_id)
        self.assertEqual(audit["retry_status"], "no_new_content")
        self.assertEqual([item["path"] for item in audit["omitted"]], ["zz_huge.txt"])
        self.assertTrue(audit["omitted"][0]["omission_reason"])

    def test_long_paths_do_not_refuse_a_valid_request(self):
        names = [f"{'z' * 200}/{'y' * 200}/long_file_{number:011d}.txt" for number in range(10)]
        self.assertEqual({len(name) for name in names}, {427})
        (self.repo_root / names[0]).parent.mkdir(parents=True)
        self.extra = {name: b"LONG\n" for name in names}
        factory, run_id = self.start([_request(*names), _PASS])
        factory.run_stage(run_id, "implement")

        self.assertEqual(len(self.calls(factory, "reviewer")), 2)
        [audit] = self.audits(factory, run_id)
        self.assertEqual(audit["requested_paths"], names)
        self.assertEqual(audit["supplied_paths"], names)

    def test_second_review_after_a_follow_up_records_a_contract_breaking_block(self):
        factory, run_id = self.start([_request(_LATE), _PASS, {**_block([], "other"), "unexpected": 1}])
        result = self.review_at_high_risk(factory, run_id)

        self.assertEqual(result["verdict"], "BLOCK")
        self.assertEqual([item["verdict"] for item in result["change_risk_reviews"]], ["PASS", "BLOCK"])
        self.assertEqual(result["evidence_retry"]["supplied_paths"], [_LATE])

    @stops_at_a_block
    def test_an_over_long_request_retrieves_nothing(self):
        def valid_then_junk(data):
            ids = [item["id"] for item in data["prerequisites"]["available_source_evidence"]]
            self.assertGreaterEqual(len(ids), 10)
            return _block(ids[:10] + ["junk"])

        self.extra = {f"n{number}.txt": b"Synthetic.\n" for number in range(6)}
        factory, run_id = self.start([valid_then_junk, _PASS])
        record = self.blocked(factory, run_id)
        self.assertEqual(record["history"][-1]["status"], "blocked")
        self.assertEqual(len(self.calls(factory, "reviewer")), 1)
        self.assertEqual(self.audits(factory, run_id), [])

    def test_request_rule_does_not_contradict_the_registry_rule(self):
        factory, run_id = self.start([_PASS])
        factory.run_stage(run_id, "implement")

        [reviewer] = self.calls(factory, "reviewer")
        description = reviewer["schema"]["properties"]["feedback_ids"]["description"]
        self.assertIn("available_source_evidence", description)
        self.assertNotIn("registry IDs only", description)
        self.assertIn("apart from an evidence request", reviewer["instructions"])

    def test_high_change_risk_second_review_sees_the_same_files(self):
        cases = (([_request(_LATE), _PASS, _PASS], 2), ([_PASS, _request(_LATE), _PASS], 1))
        for reviews, view in cases:
            with self.subTest(view):
                factory, run_id = self.start(reviews) if view == 2 else self.fresh(reviews[0])
                factory.agents.reviews = list(reviews)
                result = self.review_at_high_risk(factory, run_id)

                reviewers = self.calls(factory, "reviewer")
                self.assertEqual(len(reviewers), 3)
                self.assertEqual(_sources(reviewers[2])[_LATE]["content"], "LATE_CONTENT\n")
                self.assertEqual(result["verdict"], "PASS")
                self.assertEqual([item["verdict"] for item in result["change_risk_reviews"]], ["PASS", "PASS"])
                self.assertEqual(len({item["session_sha256"] for item in result["change_risk_reviews"]}), 2)
                self.assertEqual(result["evidence_retry"]["supplied_paths"], [_LATE])
                self.assertEqual(sum(item.startswith(_PREFIX) for item in result["evidence"]), 1)

    @stops_at_a_block
    def test_an_unusable_follow_up_keeps_the_block_and_stops_the_run(self):
        def broken(_data):
            return {"verdict": "PASS"}

        factory, run_id = self.start([_request(_LATE), broken, _PASS], attempts=2)
        # The unread follow-up stops the run, as for the analyze follow-up.
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        record = factory.store.load(run_id)["stages"]["implement"]
        self.assertEqual(record["status"], "blocked")
        self.assertEqual(record["history"][-1]["reason_code"], "insufficient_context")
        self.assertEqual(self.audits(factory, run_id)[0]["retry_status"], "review_failed")


_PART = "ui/palette.js"
_LATE_NOTE = "m11.txt"
_AUTOSAVE = "ui/zz_autosave.js"
_REFERENCE_PREFIX = "reference_source_audit_json:"
_BEFORE = "window.Palette = { colour: 'red' };\n"
_AFTER = "window.Palette = { colour: 'red', opacity: 1 };\n"
_SAVE = "function save() {\n  return JSON.stringify({ colour: Palette.colour });\n}\n"


# An implement reviewer also gets unchanged files that name what the candidate's files define (#257).
class PublicNameTests(unittest.TestCase):
    def test_names_of_assignments_and_exports(self):
        source = (
            "window.Palette = {};\nglobalThis.ToolBar ||= {};\n"
            "export default async function loadDraft() {}\nexport class Canvas {}\n"
            "export const ZOOM_STEP = 2;\nexport { undoStack, redo as redoStack };\n"
            "module.exports.saveDraft = save;\n"
        )
        self.assertEqual(
            workflow._public_names(source),
            {"Palette", "ToolBar", "loadDraft", "Canvas", "ZOOM_STEP", "undoStack", "redoStack", "saveDraft"},
        )

    def test_browser_property_names_can_still_be_exported(self):
        source = "export const status = 1;\nexport { title, once };\nexports.name = 'x';\n"
        self.assertEqual(workflow._public_names(source), {"status", "title", "once", "name"})

    def test_requested_files_come_before_reference_files_in_later_attempts(self):
        def items(prefix, path):
            return {"stage": "implement", "items": [prefix + json.dumps({"supplied_paths": [path]})]}

        state = {"evidence": [items(_REFERENCE_PREFIX, "reference.js"), items(_PREFIX, "requested.js")]}
        self.assertEqual(workflow._earlier_supplied_paths(state), ["requested.js", "reference.js"])

    def test_other_text_defines_nothing(self):
        source = (
            "window.onload = start;\nwindow.location = url;\nif (window.Palette == null) {}\n"
            "const local = 1;\nwindow.Palette.colour = 'red';\napp.window.Other = 1;\n"
        )
        self.assertEqual(workflow._public_names(source), set())


class ReferenceSourceTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text
    calls = staticmethod(ImplementEvidenceRetryTests.calls)

    def setUp(self):
        skips_premise_check(self)
        refusal.WorkerRefusalTests.setUp(self)
        # The part is named by the Issue; the autosave file is not among the selected files.
        self.issue["body"] = f"Change {_PART}."
        self.extra: dict[str, str] = {}

    def start(self, reviews, *, attempts=1, path=_PART, content=_AFTER):
        files = {f"m{number:02d}.txt": f"Synthetic note {number}.\n" for number in range(12)}
        # Program source that ranks above the autosave file, so the selection does not hold it.
        files.update({f"a{number}.js": "// change\n" for number in range(8)})
        files.update({_PART: _BEFORE, _AUTOSAVE: _SAVE, "zz_other.js": "const unrelated = 1;\n"})
        files.update(self.extra)
        for name, text in files.items():
            (self.repo_root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo_root / name).write_text(text, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "synthetic files")
        self.revision = self.git_text("rev-parse", "HEAD")
        self.repo = refusal.Repository(self.repo_root)
        factory, run_id = refusal.WorkerRefusalTests.factory(
            self,
            [refusal.WorkerRefusalTests.spec_response()]
            + [
                refusal.WorkerRefusalTests.edit_response(path, content=content + f"// {number}\n")
                for number in range(attempts)
            ],
        )
        factory.agents = _Agents(factory.agents.workers, reviews)
        factory.run_stage(run_id, "spec")
        return factory, run_id

    @staticmethod
    def audits(factory, run_id):
        return [
            json.loads(item[len(_REFERENCE_PREFIX):])
            for record in factory.store.load(run_id)["evidence"]
            if record["stage"] == "implement"
            for item in record["items"]
            if item.startswith(_REFERENCE_PREFIX)
        ]

    @staticmethod
    def audits_of_requests(factory, run_id):
        return [
            row
            for audit in ImplementEvidenceRetryTests.audits(factory, run_id)
            for row in audit["omitted"]
        ]

    def test_the_reviewer_gets_the_unchanged_file_that_uses_the_changed_global(self):
        factory, run_id = self.start([_PASS])
        factory.run_stage(run_id, "implement")

        [worker], [reviewer] = self.calls(factory, "worker"), self.calls(factory, "reviewer")
        self.assertNotIn(_AUTOSAVE, _sources(worker))
        rows = _sources(reviewer)
        self.assertEqual(rows[_AUTOSAVE]["content"], _SAVE)
        self.assertNotIn("zz_other.js", rows)
        self.assertIn("public name", reviewer["instructions"])
        offered = [item["path"] for item in reviewer["data"]["prerequisites"]["available_source_evidence"]]
        self.assertNotIn(_AUTOSAVE, offered)
        self.assertEqual(self.audits(factory, run_id), [{"supplied_paths": [_AUTOSAVE], "omitted": []}])

    def test_at_most_four_files_and_the_rest_are_recorded(self):
        self.extra = {f"ui/zz_user{number}.js": "Palette.colour;\n" for number in range(5)}
        factory, run_id = self.start([_PASS])
        factory.run_stage(run_id, "implement")

        [audit] = self.audits(factory, run_id)
        self.assertEqual(len(audit["supplied_paths"]), 4)
        self.assertEqual(
            {item["omission_reason"] for item in audit["omitted"]}, {"reference_file_limit"}
        )
        self.assertEqual(len(audit["omitted"]), 2)

    def test_secret_and_oversized_files_are_not_given(self):
        secret = "ghp_" + "a1B2" * 9
        self.extra = {
            "ui/zz_keys.js": f"Palette.token = '{secret}';\n",
            "ui/zz_huge.js": "Palette;\n" + "x" * 256_000 + "\n",
        }
        # A second reviewer answers when the change risk of the fixture is high or unknown.
        factory, run_id = self.start([_PASS, _PASS])
        factory.run_stage(run_id, "implement")

        reviewer = self.calls(factory, "reviewer")[0]
        rows = _sources(reviewer)
        self.assertNotIn(secret, json.dumps(reviewer["data"]))
        self.assertIsNone(rows.get("ui/zz_huge.js", {}).get("content"))
        self.assertEqual(rows[_AUTOSAVE]["content"], _SAVE)
        [audit] = self.audits(factory, run_id)
        self.assertEqual(audit["supplied_paths"], [_AUTOSAVE])
        self.assertEqual(audit["omitted"], [])
        # Neither is read: the analysis left one out, and the other cannot fit.
        self.assertEqual(
            {item["path"]: item["omission_reason"] for item in audit["not_searched"]},
            {"ui/zz_keys.js": "obvious_secret_content", "ui/zz_huge.js": "reference_file_too_large_to_fit"},
        )
        self.assertLessEqual(
            len(workflow._json_text(reviewer["data"]["prerequisites"]["pinned_source_files"]).encode()),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )

    def test_a_change_without_public_names_is_reviewed_as_before(self):
        factory, run_id = self.start([_PASS], path="README.md", content="Approved.\n")
        factory.run_stage(run_id, "implement")

        [reviewer] = self.calls(factory, "reviewer")
        self.assertNotIn(_AUTOSAVE, _sources(reviewer))
        self.assertNotIn("public name", reviewer["instructions"])
        self.assertEqual(self.audits(factory, run_id), [])

    @stops_at_a_block
    def test_the_next_attempt_worker_gets_the_file_too(self):
        factory, run_id = self.start([_block([], "other"), _PASS], attempts=2)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        factory.run_stage(run_id, "implement", retry_reason="independent_evidence_added")

        worker = self.calls(factory, "worker")[1]
        self.assertEqual(_sources(worker)[_AUTOSAVE]["content"], _SAVE)
        self.assertEqual(_sources(self.calls(factory, "reviewer")[1])[_AUTOSAVE]["content"], _SAVE)

    def test_a_requested_file_takes_the_place_of_the_reference_files_when_both_do_not_fit(self):
        self.extra = {
            "ui/zz_user.js": "Palette;\n" + "x" * 100_000 + "\n",
            "zz_wanted.txt": "y" * 200_000 + "\n",
        }
        factory, run_id = self.start([_request("zz_wanted.txt"), _PASS])
        factory.run_stage(run_id, "implement")

        first, second = self.calls(factory, "reviewer")
        self.assertIsNotNone(_sources(first)["ui/zz_user.js"]["content"])
        rows = _sources(second)
        self.assertIsNotNone(rows["zz_wanted.txt"]["content"])
        # The whole row goes, and the reason is kept in the record.
        self.assertNotIn("ui/zz_user.js", rows)
        final = self.audits(factory, run_id)[-1]
        self.assertIn("ui/zz_user.js", [item["path"] for item in final["omitted"]])
        self.assertNotIn("ui/zz_user.js", final["supplied_paths"])

    def test_a_reference_file_that_the_candidate_now_edits_is_not_displaced(self):
        save = _SAVE + "//" + "x" * 100_000 + "\n"
        self.extra = {_AUTOSAVE: save, "zz_wanted.txt": "y" * 200_000 + "\n"}
        factory, run_id = self.start([_block([], "other"), _request("zz_wanted.txt"), _PASS], attempts=2)
        factory.agents.workers[-1] = refusal.WorkerRefusalTests.edit_response(
            _AUTOSAVE, content="Palette.opacity;\n"
        )
        for retry_reason in (None, "independent_evidence_added"):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "implement", retry_reason=retry_reason, auto_repair=False)

        # The requested file does not fit beside the edited one, so the BLOCK that asked for it stands.
        self.assertEqual(len(self.calls(factory, "reviewer")), 2)
        for reviewer in self.calls(factory, "reviewer"):
            self.assertEqual(_sources(reviewer)[_AUTOSAVE]["content"], save)
        self.assertEqual([item["path"] for item in self.audits_of_requests(factory, run_id)], ["zz_wanted.txt"])

    def test_a_reference_file_that_the_run_needs_otherwise_is_not_displaced(self):
        sources = {
            "worker": lambda factory: patch.object(factory, "_test_failure_paths", return_value=[]),
            "earlier_worker": lambda factory: patch.object(
                workflow, "_workspace_earlier_paths", return_value=["ui/zz_user.js"]
            ),
            "test_failure": lambda factory: patch.object(
                factory, "_test_failure_paths", return_value=["ui/zz_user.js"]
            ),
        }
        self.extra = {
            "ui/zz_user.js": "Palette;\n" + "x" * 100_000 + "\n",
            "zz_wanted.txt": "y" * 200_000 + "\n",
        }
        # The first attempt records the file as a reference file of the run.
        factory, run_id = self.start([_block([], "other")], attempts=2)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement", auto_repair=False)
        self.assertIn("ui/zz_user.js", self.audits(factory, run_id)[0]["supplied_paths"])
        state = factory.store.load(run_id)
        artifact = factory._implement(state, run_id)
        for name, protect in sources.items():
            with self.subTest(name):
                factory.agents.reviews = [_request("zz_wanted.txt"), _PASS]
                factory.agents.calls.clear()
                candidate = artifact
                if name == "worker":
                    candidate = {**artifact, "workspace": {
                        "supplied_paths": ["ui/zz_user.js"], "added_bytes": 0, "rounds": 1,
                    }}
                with protect(factory):
                    factory._review("implement", candidate, state, run_id)

                for reviewer in self.calls(factory, "reviewer"):
                    self.assertIsNotNone(_sources(reviewer)["ui/zz_user.js"]["content"])

    def test_module_and_commonjs_typescript_files_are_searched(self):
        self.extra = {"ui/zz_user.mts": "Palette;\n", "ui/zz_user.cts": "Palette;\n"}
        factory, run_id = self.start([_PASS])
        factory.run_stage(run_id, "implement")

        rows = _sources(self.calls(factory, "reviewer")[0])
        self.assertEqual({"ui/zz_user.mts", "ui/zz_user.cts"} - set(rows), set())

    def test_a_login_named_reference_file_gets_the_same_content_check_as_other_sources(self):
        plain = "Palette;\n"
        # Only a file with this name is held to the stricter check of the value.
        risky = "Palette;\nconst apiTo" "ken: string = 'S3cretValue99';\n"
        self.assertFalse(workflow.sources._contains_obvious_secret(risky))
        self.extra = {"ui/token.js": plain, "ui/password.ts": risky}
        factory, run_id = self.start([_PASS, _PASS])
        factory.run_stage(run_id, "implement")

        rows = _sources(self.calls(factory, "reviewer")[0])
        self.assertEqual(rows["ui/token.js"]["content"], plain)
        self.assertNotIn("ui/password.ts", rows)
        # Even if the analysis listed it, reading it for the reviewer refuses it.
        analysis = factory.store.load(run_id)["stages"]["analyze"]["artifact"]
        blob = self.git_text("rev-parse", f"{self.revision}:ui/password.ts")
        entry = {"path": "ui/password.ts", "blob": blob, "size": len(risky), "excerpt": ""}
        analysis = {**analysis, "files": [*analysis["files"], entry]}
        view, audit = workflow._add_referencing_sources(
            self.repo, self.revision, analysis, [], [{"path": _PART, "content": _AFTER}],
            max_bytes=workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        self.assertNotIn("ui/password.ts", [row["path"] for row in view])
        self.assertIn({"path": "ui/password.ts", "omission_reason": "secret_content"}, audit["omitted"])

    def test_a_requested_file_that_can_never_fit_leaves_the_reference_files(self):
        self.extra = {"zz_wanted.txt": "y" * 255_990 + "\n"}
        factory, run_id = self.start([_request("zz_wanted.txt", _LATE_NOTE), _PASS])
        factory.run_stage(run_id, "implement")

        second = self.calls(factory, "reviewer")[1]
        self.assertEqual(_sources(second)[_AUTOSAVE]["content"], _SAVE)
        self.assertEqual(self.audits(factory, run_id)[-1]["supplied_paths"], [_AUTOSAVE])

    def test_a_row_that_the_credential_screen_would_read_is_left_out(self):
        # The file passes the screen line by line; its JSON row, with the break escaped, does not.
        risky = "Palette; // to" "ken: 'first\nsecond part'\n"
        self.assertFalse(workflow.sources._contains_obvious_secret(risky))
        self.extra = {"ui/zz_risky.js": risky}
        factory, run_id = self.start([_PASS, _PASS])
        factory.run_stage(run_id, "implement")

        rows = _sources(self.calls(factory, "reviewer")[0])
        self.assertNotIn("ui/zz_risky.js", rows)
        self.assertEqual(rows[_AUTOSAVE]["content"], _SAVE)
        self.assertEqual(
            self.audits(factory, run_id)[0]["omitted"],
            [{"path": "ui/zz_risky.js", "omission_reason": "secret_content"}],
        )

    def test_the_number_of_files_searched_is_bounded(self):
        self.extra = {"ui/zz_user.js": "Palette.colour;\n"}
        factory, run_id = self.start([_PASS])
        with patch.object(workflow, "MAX_REFERENCE_CANDIDATES", 1):
            factory.run_stage(run_id, "implement")

        [audit] = self.audits(factory, run_id)
        # The closest folder is searched first; of its files, the first by name.
        self.assertEqual(audit["supplied_paths"], [_AUTOSAVE] if _AUTOSAVE < "ui/zz_user.js" else ["ui/zz_user.js"])
        self.assertGreater(audit["candidates_over_limit"], 0)

    def test_a_failed_search_is_recorded_and_does_not_stop_the_review(self):
        factory, run_id = self.start([_PASS])
        with patch.object(workflow, "_referencing_paths", side_effect=OSError("synthetic")):
            factory.run_stage(run_id, "implement")

        self.assertEqual(
            self.audits(factory, run_id), [{"supplied_paths": [], "omitted": [], "search_failed": True}]
        )

    def test_a_name_that_the_change_removes_is_still_followed(self):
        factory, run_id = self.start([_PASS], content="const none = 1;\n")
        factory.run_stage(run_id, "implement")

        self.assertEqual(_sources(self.calls(factory, "reviewer")[0])[_AUTOSAVE]["content"], _SAVE)

    def test_the_second_review_after_a_follow_up_keeps_the_reference_record(self):
        self.extra = {"zz_wanted.txt": "Synthetic.\n"}
        factory, run_id = self.start([_request("zz_wanted.txt"), _PASS, _PASS])
        state = factory.store.load(run_id)
        artifact = factory._implement(state, run_id)
        artifact = {**artifact, "change_risk": {**artifact["change_risk"], "band": "high"}}
        result = factory._review("implement", artifact, state, run_id)

        self.assertEqual(len(self.calls(factory, "reviewer")), 3)
        self.assertEqual(sum(item.startswith(_REFERENCE_PREFIX) for item in result["evidence"]), 1)

    def test_both_change_risk_reviews_see_the_file_and_the_record_is_kept(self):
        factory, run_id = self.start([_PASS, _PASS])
        state = factory.store.load(run_id)
        artifact = factory._implement(state, run_id)
        artifact = {**artifact, "change_risk": {**artifact["change_risk"], "band": "high"}}
        result = factory._review("implement", artifact, state, run_id)

        for reviewer in self.calls(factory, "reviewer"):
            self.assertEqual(_sources(reviewer)[_AUTOSAVE]["content"], _SAVE)
        self.assertEqual(sum(item.startswith(_REFERENCE_PREFIX) for item in result["evidence"]), 1)


def _note(text, reason="Not required by the approved criteria."):
    return {"text": text, "reason": reason}


def _with(response, *advisories):
    """Add advisories to a queued review answer."""
    def answer(data):
        value = response(data) if callable(response) else response
        return {**value, "advisories": list(advisories)}

    return answer


class _AdvisoryAgents(_Agents):
    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if "advisories" in schema.get("properties", {}) and "advisories" not in response:
            response = {**response, "advisories": []}
        return response, metadata


class ReviewAdvisoryTests(unittest.TestCase):
    """A --review-advisories run keeps findings that do not block apart, privately (#206)."""

    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text
    setUp = ImplementEvidenceRetryTests.setUp
    calls = staticmethod(ImplementEvidenceRetryTests.calls)

    def start(self, reviews, *, attempts=1, chosen=True):
        original = workflow.Factory.new_run
        with patch.object(
            workflow.Factory, "new_run", lambda factory: original(factory, review_advisories=chosen)
        ), patch(__name__ + "._Agents", _AdvisoryAgents):
            return ImplementEvidenceRetryTests.start(self, reviews, attempts=attempts)

    def advisories(self, factory, run_id):
        return [
            (item["attempt"], item["status"], [note["text"] for note in item["advisories"]])
            for item in factory.store.review_advisories_report(run_id) if item["stage"] == "implement"
        ]

    def test_a_pass_keeps_its_advisories(self):
        factory, run_id = self.start([_with(_PASS, _note("ADVISORY_ONE"))])
        factory.run_stage(run_id, "implement")

        self.assertEqual(self.advisories(factory, run_id), [(1, "passed", ["ADVISORY_ONE"])])
        self.assertEqual(factory.status(run_id)["review_advisories"], {"requirements": 0, "spec": 0, "implement": 1})
        self.assertNotIn("ADVISORY_ONE", json.dumps(factory.store.load(run_id)))

    @stops_at_a_block
    def test_a_block_with_only_advisories_stays_a_block_and_the_retry_never_sees_them(self):
        factory, run_id = self.start(
            [_with({**_block(["REQ-001"], "requirement_mismatch"), "evidence": ["Nothing blocks."]},
                   _note("ADVISORY_ONLY")),
             _PASS], attempts=2,
        )
        record = self.blocked(factory, run_id)
        self.assertEqual(record["history"][-1]["status"], "blocked")
        self.assertEqual(record["history"][-1]["feedback_ids"], ["REQ-001"])
        factory.run_stage(run_id, "implement", retry_reason="review_feedback_applied")

        sent = json.dumps([[call["instructions"], call["data"]] for call in factory.agents.calls])
        self.assertNotIn("ADVISORY_ONLY", sent)
        self.assertEqual(self.advisories(factory, run_id), [(1, "blocked", ["ADVISORY_ONLY"])])
        notes = factory.store.review_notes_report(run_id)
        self.assertNotIn("ADVISORY_ONLY", json.dumps(notes))

    blocked = ImplementEvidenceRetryTests.blocked

    def review_at_high_risk(self, factory, run_id):
        state = factory.store.load(run_id)
        artifact = factory._implement(state, run_id)
        artifact = {**artifact, "change_risk": {**artifact["change_risk"], "band": "high"}}
        return factory._review("implement", artifact, state, run_id)

    def test_a_follow_up_and_a_second_review_add_to_the_advisories(self):
        factory, run_id = self.start([
            _with(_request(_LATE), _note("FIRST")),
            _with(_PASS, _note("FOLLOW_UP"), _note("FIRST")),
            _with(_PASS, _note("SECOND"), _note("FOLLOW_UP")),
        ])
        result = self.review_at_high_risk(factory, run_id)

        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(
            [item["text"] for item in result["review_advisories"]], ["FIRST", "FOLLOW_UP", "SECOND"])

    def test_a_follow_up_of_the_second_review_adds_to_the_advisories(self):
        factory, run_id = self.start([
            _with(_PASS, _note("FIRST")),
            _with(_request(_LATE), _note("SECOND")),
            _with(_PASS, _note("FOLLOW_UP")),
        ])
        result = self.review_at_high_risk(factory, run_id)

        self.assertEqual(
            [item["text"] for item in result["review_advisories"]], ["FIRST", "SECOND", "FOLLOW_UP"])

    def test_an_unusable_follow_up_keeps_the_advisories_of_the_standing_block(self):
        factory, run_id = self.start([
            _with(_request(_LATE), _note("FIRST")), {**_PASS, "unexpected": True},
        ])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement", auto_repair=False)

        self.assertEqual(self.advisories(factory, run_id), [(1, "blocked", ["FIRST"])])

    def test_advisories_are_cut_counted_and_screened(self):
        fake_key = "-----BEGIN RSA " + "PRIVATE KEY-----"
        items = [_note(f"N{number:02d}" + "x" * 600, "r" * 400) for number in range(14)]
        factory, run_id = self.start([_with(_PASS, _note("  "), *items)])
        factory.run_stage(run_id, "implement")

        [entry] = factory.store.review_advisories_report(run_id)
        self.assertEqual(len(entry["advisories"]), state_module.MAX_REVIEW_ADVISORIES_PER_REVIEW)
        self.assertEqual(
            {(len(item["text"]), len(item["reason"])) for item in entry["advisories"]}, {(500, 300)})
        self.assertEqual(
            state_module.bounded_review_advisories([_note(fake_key), _note("ok", fake_key), _note("kept")], 10),
            [_note("kept")],
        )

    @stops_at_a_block
    def test_a_credential_in_an_advisory_is_treated_as_in_the_review_text(self):
        fake_key = "-----BEGIN RSA " + "PRIVATE KEY-----"
        factory, run_id = self.start([_with(_PASS, _note(fake_key))])
        record = self.blocked(factory, run_id)

        self.assertEqual(record["status"], "failed")
        self.assertEqual(factory.store.review_advisories_report(run_id), [])
        database = factory.store.run_dir(run_id) / "state.sqlite3"
        self.assertNotIn(fake_key.encode(), database.read_bytes())

    def test_a_changed_record_is_not_shown(self):
        factory, run_id = self.start([_with(_PASS, _note("ADVISORY_ONE"))])
        factory.run_stage(run_id, "implement")
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")) as db, db:
            db.execute("UPDATE review_advisories SET payload = replace(payload, 'ADVISORY_ONE', 'CHANGED')")

        [entry] = factory.store.review_advisories_report(run_id)
        self.assertEqual((entry["available"], entry["advisories"]), (False, []))
        self.assertIsNone(factory.status(run_id)["review_advisories"]["implement"])
        shown = cli._safe_status(factory.status(run_id))
        self.assertEqual(shown["review_advisories"]["implement"], "unavailable")

    def test_a_requirements_review_takes_advisories_too(self):
        factory, run_id = self.start([])
        state = factory.store.load(run_id)
        artifact = state["stages"]["requirements"]["artifact"]
        factory._review_once("requirements", artifact, state, run_id)

        review = factory.agents.calls[-1]
        self.assertEqual((review["stage"], review["role"]), ("requirements", "reviewer"))
        self.assertIn("advisories", review["schema"]["required"])
        self.assertIn(workflow._ADVISORY_REPORT_INSTRUCTIONS["requirements"], review["instructions"])

    def test_only_implement_may_note_additions(self):
        texts = workflow._ADVISORY_REPORT_INSTRUCTIONS
        self.assertEqual(set(texts), set(state_module.ADVISORY_STAGES))
        for stage in ("requirements", "spec"):
            blocking, advisory = texts[stage].split("What is only an advisory:")
            self.assertIn("unsupported by the approved inputs or added to them", blocking)
            self.assertIn("ambiguous requirement or criterion", blocking)
            self.assertIn("criterion too weak", blocking)
            for word in ("addition", "abstraction", "configuration"):
                self.assertNotIn(word, advisory)
        advisory = texts["implement"].split("What is only an advisory:")[1]
        self.assertIn("backward-compatible addition that nobody asked for", advisory)
        self.assertIn("unnecessary configuration or abstraction", advisory)

    def test_security_blocks_and_unchanged_behavior_keeps_its_limits(self):
        for stage, text in workflow._ADVISORY_REPORT_INSTRUCTIONS.items():
            with self.subTest(stage):
                blocking, advisory = text.split("What is only an advisory:")
                for word in ("security problem", "authorization", "injection", "data exposure or loss"):
                    self.assertIn(word, blocking)
                self.assertNotIn("was there before this change", advisory)
                self.assertIn("the candidate leaves unchanged, unless", advisory)
                self.assertIn("something that it does not meet", advisory)
                self.assertIn(
                    "never covers security, secret or authentication problems, unsafe edits, or anything the "
                    "candidate breaks or makes worse", advisory)

    def test_bounding_advisories_twice_changes_nothing(self):
        cases = [
            _note(" " * 500 + "x"), _note("y" * 499 + " z"), _note("kept", " " * 300 + "why"),
            _note(" \n "), _note("a" * 600, "b " * 200),
        ]
        once = state_module.bounded_review_advisories(cases, 10)
        self.assertEqual(state_module.bounded_review_advisories(once, 10), once)
        self.assertEqual([item["text"] for item in once], ["x", "y" * 499, "kept", "a" * 500])
        self.assertEqual(once[2]["reason"], "why")

    def test_the_cut_text_is_screened_too(self):
        cut = "c" * state_module.MAX_ADVISORY_TEXT_CHARS
        with patch.object(state_module.sources, "_contains_obvious_secret", lambda value, *_: value == cut):
            self.assertEqual(state_module.bounded_review_advisories([_note(cut + "d"), _note("kept")], 10),
                             [_note("kept")])

    def test_a_padded_advisory_can_be_read_back(self):
        factory, run_id = self.start([_with(_PASS, _note(" " * 500 + "x"))])
        factory.run_stage(run_id, "implement")

        self.assertEqual(self.advisories(factory, run_id), [(1, "passed", ["x"])])

    def test_the_option_cannot_be_added_to_a_saved_run(self):
        factory, run_id = self.start([], chosen=False)
        calls = len(factory.agents.calls)
        error = io.StringIO()
        with redirect_stderr(error), redirect_stdout(io.StringIO()):
            code = cli.main(
                ["stage", "implement", "--repo", str(self.repo_root), "--run", run_id,
                 "--review-advisories", "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: factory,
            )
        self.assertNotEqual(code, 0)
        self.assertEqual(json.loads(error.getvalue())["reason_code"], "review_advisories_not_chosen_at_creation")
        self.assertEqual(len(factory.agents.calls), calls)
        self.assertNotIn("review_advisories", factory.store.load(run_id))

    def test_queue_saves_the_choice_in_a_form_that_older_dispatchers_refuse(self):
        plain = queue_dispatch._config(self.repo_object(), "requirements", None, None, ())
        chosen = queue_dispatch._config(
            self.repo_object(), "requirements", None, None, (), review_advisories=True)
        both = queue_dispatch._config(
            self.repo_object(), "requirements", None, None, (), workspace=True, review_advisories=True)
        self.assertNotIn("review_advisories", plain)
        self.assertEqual((plain["version"], chosen["version"], both["version"]), (1, 3, 3))
        for config in (plain, chosen, both):
            self.assertTrue(queue_dispatch._binding_matches(config, self.repo_object()))
        self.assertFalse(queue_dispatch._binding_matches({**chosen, "version": 1}, self.repo_object()))
        for command in (["queue", "add", "--issue", "o/r#1"], ["start", "--allow-model-data"],
                        ["stage", "analyze", "--allow-model-data"]):
            args = cli.build_parser().parse_args([*command, "--repo", ".", "--review-advisories"])
            self.assertTrue(args.review_advisories)

    def repo_object(self):
        return refusal.Repository(self.repo_root)


if __name__ == "__main__":
    unittest.main()
