"""A retried implementation receives what the last independent review rejected."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from factory import cli, improvements, workflow
from factory.state import StateError

import test_worker_refusal as refusal


_FINDING = "REQ-001 is unmet: FINDING_CANARY_187 keeps no boundary line."
_CANDIDATE = "REJECTED_CANDIDATE_CANARY_187"


class _BlockingAgents(refusal._QueueAgents):
    """Answer implement reviews from a queue, and pass every other review."""

    def __init__(self, workers, reviews):
        super().__init__(workers)
        self.reviews = list(reviews)

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage != "implement" or role != "reviewer":
            return response, metadata
        response = self.reviews.pop(0)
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
                        {
                            "id": item,
                            "disposition": "cleared" if cleared else "confirmed",
                            "evidence": f"RESOLUTION_CANARY_187 for {item}.",
                        }
                        for item in obligation["feedback_ids"]
                    ],
                },
            }
        return response, metadata


def _block(finding=_FINDING, **changes):
    return {
        "verdict": "BLOCK",
        "evidence": [finding],
        "reason_code": "requirement_mismatch",
        "feedback_ids": ["REQ-001"],
        **changes,
    }


_PASS = {
    "verdict": "PASS",
    "evidence": ["The fixture candidate meets REQ-001."],
    "reason_code": "none",
    "feedback_ids": [],
}


class RejectedCandidateTests(refusal.WorkerRefusalTests):
    def blocked_run(self, workers, reviews):
        factory, run_id = self.factory([self.spec_response(), *workers])
        factory.agents = _BlockingAgents(factory.agents.workers, reviews)
        factory.run_stage(run_id, "spec")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        self.assertEqual(self.implement(factory, run_id)["status"], "blocked")
        return factory, run_id

    @staticmethod
    def implement(factory, run_id):
        return factory.store.load(run_id)["stages"]["implement"]

    @staticmethod
    def calls(factory, role):
        return [
            call for call in factory.agents.calls
            if call["stage"] == "implement" and call["role"] == role
        ]

    def retry(self, factory, run_id):
        return factory.run_stage(run_id, "implement", retry_reason="review_feedback_applied")

    def rejected(self, factory, position=-1):
        return self.calls(factory, "worker")[position]["data"].get("rejected_attempt")

    def test_retry_worker_receives_findings_and_rejected_diff_and_reviewer_does_not(self):
        factory, run_id = self.blocked_run(
            [
                self.edit_response(content=f"{_CANDIDATE}\n"),
                self.edit_response(content="Second revision.\n"),
            ],
            [_block(), _PASS],
        )
        self.assertNotIn("rejected_attempt", self.calls(factory, "worker")[0]["data"])
        self.retry(factory, run_id)

        rejected = self.rejected(factory)
        self.assertEqual(rejected["attempt"], 1)
        self.assertEqual(rejected["reason_code"], "requirement_mismatch")
        self.assertEqual(rejected["feedback_ids"], ["REQ-001"])
        self.assertEqual(rejected["reviewer_findings"], [_FINDING])
        [item] = rejected["candidate"]
        self.assertEqual(item["path"], "README.md")
        self.assertIn(f"+{_CANDIDATE}", item["diff"])
        self.assertIn("-Approved pinned source.", item["diff"])
        self.assertIn("rejected_attempt", self.calls(factory, "worker")[1]["instructions"])

        reviewer = self.calls(factory, "reviewer")[1]
        shown = json.dumps(reviewer["data"]) + reviewer["instructions"]
        for hidden in ("FINDING_CANARY_187", _CANDIDATE, "rejected_attempt"):
            self.assertNotIn(hidden, shown)

    def test_stored_text_stays_out_of_state_and_status(self):
        factory, run_id = self.blocked_run(
            [self.edit_response(content=f"{_CANDIDATE}\n")], [_block()]
        )
        for value in (
            factory.store.load(run_id),
            cli._safe_status(factory.status(run_id)),
        ):
            serialized = json.dumps(value, default=str)
            self.assertNotIn("FINDING_CANARY_187", serialized)
            self.assertNotIn(_CANDIDATE, serialized)

    def test_improvement_text_may_not_copy_the_saved_findings(self):
        factory, run_id = self.blocked_run([self.edit_response()], [_block()])
        state = factory.store.load(run_id)
        self.assertTrue(improvements._copies_private_text(factory.store, state, [_FINDING]))

    def test_findings_survive_a_refused_attempt_and_include_unresolved_answers(self):
        factory, run_id = self.blocked_run(
            [
                self.edit_response(content="First revision.\n"),
                self.edit_response("../outside", content="refused\n"),
                self.edit_response(content="Second revision.\n"),
                self.edit_response(content="Third revision.\n"),
            ],
            [_block(), _block("Still missing the boundary.")],
        )
        with self.assertRaises(StateError):
            self.retry(factory, run_id)
        with self.assertRaises(StateError):
            self.retry(factory, run_id)
        self.assertEqual(self.rejected(factory)["attempt"], 1)
        self.assertEqual(self.rejected(factory)["reviewer_findings"], [_FINDING])
        self.assertEqual(self.implement(factory, run_id)["history"][-1]["status"], "blocked")

        repair = factory.store.implement_rejection(run_id, 3)
        self.assertEqual(
            repair["findings"],
            ["Still missing the boundary.", "REQ-001 confirmed: RESOLUTION_CANARY_187 for REQ-001."],
        )

    def test_contract_breaking_block_hands_over_the_candidate_without_its_text(self):
        factory, run_id = self.blocked_run(
            [
                self.edit_response(content=f"{_CANDIDATE}\n"),
                self.edit_response(content="Second revision.\n"),
            ],
            [_block(evidence=["DROPPED_CANARY_187"] * 13), _PASS],
        )
        self.retry(factory, run_id)
        rejected = self.rejected(factory)
        self.assertNotIn("reviewer_findings", rejected)
        self.assertIn(_CANDIDATE, rejected["candidate"][0]["diff"])
        self.assertNotIn("DROPPED_CANARY_187", json.dumps(rejected))

    def test_oversized_candidate_file_is_named_but_not_sent(self):
        large = "x" * workflow.MAX_REJECTED_CANDIDATE_BYTES + "\n"
        factory, run_id = self.blocked_run(
            [self.edit_response(content=large), self.edit_response()],
            [_block(), _PASS],
        )
        self.retry(factory, run_id)
        rejected = self.rejected(factory)
        self.assertEqual(
            rejected["candidate"], [{"path": "README.md", "omission_reason": "size_limit"}]
        )
        self.assertEqual(rejected["reviewer_findings"], [_FINDING])

    def test_missing_or_changed_record_is_left_out_and_does_not_stop_the_retry(self):
        for statement in (
            "DROP TABLE implement_rejected_candidate",
            "UPDATE implement_rejected_candidate SET payload = "
            "replace(payload, 'FINDING_CANARY_187', 'CHANGED')",
        ):
            with self.subTest(statement=statement.split()[0]):
                factory, run_id = self.blocked_run(
                    [
                        self.edit_response(content="First revision.\n"),
                        self.edit_response(content="Second revision.\n"),
                    ],
                    [_block(), _PASS],
                )
                database = factory.store.run_dir(run_id) / "state.sqlite3"
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute(statement)
                self.retry(factory, run_id)
                self.assertNotIn("rejected_attempt", self.calls(factory, "worker")[1]["data"])
                self.assertEqual(self.implement(factory, run_id)["status"], "passed")


# The inherited refusal tests already run in their own module.
for _name in [name for name in vars(refusal.WorkerRefusalTests) if name.startswith("test_")]:
    setattr(RejectedCandidateTests, _name, None)


if __name__ == "__main__":
    import unittest

    unittest.main()
