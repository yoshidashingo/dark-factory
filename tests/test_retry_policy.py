import copy
import unittest

from factory import retry_policy
from factory.state import FAILED_AFTER_BLOCK

from factory.retry_policy import should_retry_transient


def _blocked(attempt, *, reason="requirement_mismatch", failed=(), emitted=(), verdict="BLOCK"):
    return {"attempt": attempt, "status": "blocked", "reason_code": reason, "reviewer_verdict": verdict,
            "failed_check_ids": list(failed), "emitted_check_ids": list(emitted), "started_at_ms": attempt}


def _record(*entries, status=None):
    return {"status": status or entries[-1]["status"], "attempts": len(entries), "history": list(entries)}


def _review(*dispositions):
    return {"prior_block_resolution": {"feedback": [
        {"id": f"REQ-{index:03}", "disposition": value} for index, value in enumerate(dispositions)]}}


class AutoRepairDecisionTests(unittest.TestCase):
    def decide(self, record, *, review=None, deliverable=True, continued_from=None):
        return retry_policy.auto_repair_decision(
            record, max_attempts=3, last_review=review, deliverable=deliverable,
            continued_from=continued_from)

    def test_nothing_to_decide(self):
        for record in (
            {"status": "pending", "attempts": 0, "history": []},
            _record({"attempt": 1, "status": "failed", "failure_class": "model_timeout"}),
            _record(_blocked(1), {"attempt": 2, "status": "passed"}),
        ):
            self.assertIsNone(self.decide(record))

    def test_running_record_is_not_decided(self):
        record = _record(_blocked(1), {"attempt": 2, "status": "running"})
        self.assertIsNone(self.decide(record))

    def test_first_block_continues(self):
        self.assertEqual(self.decide(_record(_blocked(1)))[0], "continue")

    def test_second_block_needs_a_resolution_or_a_new_reason(self):
        same = _record(_blocked(1), _blocked(2))
        self.assertEqual(self.decide(same, review=_review("confirmed")), ("stop", "no_progress"))
        self.assertEqual(self.decide(same, review=None), ("stop", "no_progress"))
        self.assertEqual(self.decide(same, review=_review("confirmed", "cleared"))[0], "continue")
        changed = _record(_blocked(1), _blocked(2, reason="other"))
        self.assertEqual(self.decide(changed, review=_review("confirmed"))[0], "continue")

    def test_214_timeout_needs_a_deliverable_block(self):
        record = _record(_blocked(1), {"attempt": 2, "status": "failed", "failure_class": "model_timeout"})
        self.assertEqual(self.decide(record, continued_from=1), ("continue", "timeout"))
        self.assertEqual(
            self.decide(record, continued_from=1, deliverable=False), ("stop", "review_unreadable"))

    def test_214_a_check_cut_off_the_saved_list_is_not_resolved(self):
        ids = [f"c{index:02}" for index in range(12)]
        previous = _blocked(1, failed=ids[:10], emitted=ids)
        # c00 still fails, but ten other failures pushed it off the saved list.
        latest = _blocked(2, failed=ids[1:11], emitted=ids[1:11] + ids[:1])
        self.assertEqual(retry_policy.resolved_findings(previous, latest, None), 0)
        review = {"checks": [{"id": item, "passed": False} for item in ids]}
        self.assertEqual(retry_policy.resolved_findings(previous, latest, review), 0)
        review["checks"][0]["passed"] = True
        self.assertEqual(retry_policy.resolved_findings(previous, latest, review), 1)

    def test_a_check_that_stopped_failing_counts(self):
        record = _record(_blocked(1, failed=["a"], emitted=["a"]), _blocked(2, emitted=["a"]))
        self.assertEqual(self.decide(record)[0], "continue")

    def test_check_not_emitted_is_not_resolved(self):
        record = _record(_blocked(1, failed=["a"], emitted=["a"]), _blocked(2, emitted=["b"]))
        self.assertEqual(retry_policy.resolved_findings(*record["history"], None), 0)
        self.assertEqual(self.decide(record), ("stop", "no_progress"))

    def test_cap_stops(self):
        record = _record(_blocked(1), _blocked(2, reason="other"), _blocked(3))
        self.assertEqual(self.decide(record), ("stop", "attempts_exhausted"))

    def test_undeliverable_block(self):
        self.assertEqual(self.decide(_record(_blocked(1)), deliverable=False), ("stop", "review_unreadable"))
        checks = _record(_blocked(1, verdict="PASS"))
        self.assertEqual(self.decide(checks, deliverable=False), ("stop", "nothing_to_repair"))

    def test_latest_attempt_that_is_not_a_block(self):
        def after(**entry):
            return _record(_blocked(1), {"attempt": 2, "status": "failed", **entry})

        timeout = after(failure_class="model_timeout")
        self.assertEqual(self.decide(timeout, continued_from=1)[0], "continue")
        self.assertEqual(self.decide(timeout), ("stop", "not_repairable"))
        self.assertEqual(self.decide(after(failure_class="blocked_artifact_replay")), ("stop", "same_artifact"))
        ended = after(failure_class="unknown", cause={"message": "x. " + FAILED_AFTER_BLOCK})
        self.assertEqual(self.decide(ended), ("stop", "review_unreadable"))
        for code in ("edit_rejected", "sensitive_path", "control_path", "response_contract"):
            self.assertEqual(self.decide(after(failure_class=code), continued_from=1), ("stop", "not_repairable"))

    def test_interrupted_auto_attempt_stops(self):
        record = _record(_blocked(1), {"attempt": 2, "status": "interrupted"})
        self.assertEqual(self.decide(record, continued_from=1), ("stop", "interrupted"))

    def test_malformed_input_stops(self):
        for record in (None, {}, {"status": "blocked", "attempts": 2, "history": [_blocked(1)]},
                       {"status": "blocked", "attempts": 1, "history": ["x"]}):
            self.assertEqual(self.decide(record), ("stop", "not_repairable"), record)


class RetryPolicyTests(unittest.TestCase):
    def state(self, *, attempts=1, status="failed", failure_class="model_timeout"):
        history = [
            {"attempt": index, "status": "failed", "failure_class": "response_contract"}
            for index in range(1, attempts)
        ]
        history.append({"attempt": attempts, "status": status, "failure_class": failure_class})
        return {"stages": {"analyze": {"status": status, "attempts": attempts, "history": history}}}

    def test_retry_requires_new_persisted_transient_failure_and_remaining_stage_budget(self):
        self.assertTrue(
            should_retry_transient(
                self.state(), "analyze", expected_attempt=1, max_stage_attempts=3
            )
        )
        self.assertFalse(
            should_retry_transient(
                self.state(attempts=3), "analyze", expected_attempt=3, max_stage_attempts=3
            )
        )

    def test_retry_requires_a_strict_matching_attempt_receipt(self):
        valid_state = self.state()
        for receipt in (None, True, False, 1.0, "1", 0, -1, 2):
            with self.subTest(receipt=receipt):
                self.assertFalse(
                    should_retry_transient(
                        valid_state,
                        "analyze",
                        expected_attempt=receipt,
                        max_stage_attempts=3,
                    )
                )

        missing_ordinal = self.state()
        del missing_ordinal["stages"]["analyze"]["history"][-1]["attempt"]
        self.assertFalse(
            should_retry_transient(
                missing_ordinal,
                "analyze",
                expected_attempt=1,
                max_stage_attempts=3,
            )
        )

        wrong_ordinal = self.state(attempts=2)
        self.assertFalse(
            should_retry_transient(
                wrong_ordinal,
                "analyze",
                expected_attempt=1,
                max_stage_attempts=3,
            )
        )

        wrong_failure_class = self.state()
        wrong_failure_class["stages"]["analyze"]["history"][-1]["failure_class"] = (
            "response_contract"
        )
        self.assertFalse(
            should_retry_transient(
                wrong_failure_class,
                "analyze",
                expected_attempt=1,
                max_stage_attempts=3,
            )
        )

        with self.assertRaises(TypeError):
            should_retry_transient(valid_state, "analyze", max_stage_attempts=3)

    def test_block_and_deterministic_or_contract_failures_are_never_auto_retried(self):
        for state in (
            self.state(status="blocked", failure_class="model_timeout"),
            self.state(failure_class="edit_rejected"),
            self.state(failure_class="response_contract"),
            self.state(failure_class="unknown"),
        ):
            with self.subTest(state=state):
                self.assertFalse(
                    should_retry_transient(
                        state,
                        "analyze",
                        expected_attempt=1,
                        max_stage_attempts=3,
                    )
                )

    def test_resume_uses_persisted_attempt_number_without_resetting(self):
        previous = self.state(attempts=2, failure_class="response_contract")
        self.assertFalse(
            should_retry_transient(
                previous, "analyze", expected_attempt=2, max_stage_attempts=3
            )
        )
        resumed = copy.deepcopy(previous)
        resumed["stages"]["analyze"]["history"][-1]["failure_class"] = "model_timeout"
        self.assertTrue(
            should_retry_transient(
                resumed, "analyze", expected_attempt=2, max_stage_attempts=3
            )
        )
        resumed["stages"]["analyze"]["attempts"] = 3
        self.assertFalse(
            should_retry_transient(
                resumed, "analyze", expected_attempt=2, max_stage_attempts=3
            )
        )

    def test_malformed_or_foreign_state_fails_closed(self):
        cases = (
            None,
            {},
            {"stages": {"analyze": {"status": "failed", "attempts": True, "history": []}}},
            {"stages": {"analyze": {"status": "failed", "attempts": 1, "history": []}}},
            {"stages": {"analyze": {"status": "failed", "attempts": 1, "history": [
                {"attempt": 1, "status": "failed", "failure_class": ["model_timeout"]}
            ]}}},
        )
        for state in cases:
            with self.subTest(state=state):
                self.assertFalse(
                    should_retry_transient(
                        state,
                        "analyze",
                        expected_attempt=1,
                        max_stage_attempts=3,
                    )
                )
        self.assertFalse(
            should_retry_transient(
                self.state(), "unknown", expected_attempt=1, max_stage_attempts=3
            )
        )


if __name__ == "__main__":
    unittest.main()
