import copy
import unittest

from factory.retry_policy import should_retry_transient


class RetryPolicyTests(unittest.TestCase):
    def state(self, *, attempts=1, status="failed", failure_class="model_timeout"):
        history = [
            {"attempt": index, "status": "failed", "failure_class": "response_contract"}
            for index in range(1, attempts)
        ]
        history.append({"attempt": attempts, "status": status, "failure_class": failure_class})
        return {"stages": {"analyze": {"status": status, "attempts": attempts, "history": history}}}

    def test_retry_requires_new_persisted_transient_failure_and_remaining_stage_budget(self):
        self.assertTrue(should_retry_transient(self.state(), "analyze", max_stage_attempts=3))
        self.assertFalse(
            should_retry_transient(self.state(attempts=3), "analyze", max_stage_attempts=3)
        )

    def test_block_and_deterministic_or_contract_failures_are_never_auto_retried(self):
        for state in (
            self.state(status="blocked", failure_class="model_timeout"),
            self.state(failure_class="edit_rejected"),
            self.state(failure_class="response_contract"),
            self.state(failure_class="unknown"),
        ):
            with self.subTest(state=state):
                self.assertFalse(should_retry_transient(state, "analyze", max_stage_attempts=3))

    def test_resume_uses_persisted_attempt_number_without_resetting(self):
        previous = self.state(attempts=2, failure_class="response_contract")
        self.assertFalse(should_retry_transient(previous, "analyze", max_stage_attempts=3))
        resumed = copy.deepcopy(previous)
        resumed["stages"]["analyze"]["history"][-1]["failure_class"] = "model_timeout"
        self.assertTrue(should_retry_transient(resumed, "analyze", max_stage_attempts=3))
        resumed["stages"]["analyze"]["attempts"] = 3
        self.assertFalse(should_retry_transient(resumed, "analyze", max_stage_attempts=3))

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
                self.assertFalse(should_retry_transient(state, "analyze", max_stage_attempts=3))
        self.assertFalse(should_retry_transient(self.state(), "unknown", max_stage_attempts=3))


if __name__ == "__main__":
    unittest.main()
