import copy
import unittest

from factory.runtime_profile import (
    RuntimeProfileError,
    make_call_record,
    project_call_records,
    validate_call_record,
    validate_timeout_overrides,
)
from factory.state import Store


class RuntimeProfileTests(unittest.TestCase):
    def record(self, **overrides):
        values = {
            "stage": "analyze",
            "role": "worker",
            "requested_timeout_seconds": 180,
            "effective_timeout_seconds": 180,
            "elapsed_ms": 27,
            "outcome": "completed",
            "executor_version": "0.162.1",
            "executor_version_source": "codex --version",
        }
        values.update(overrides)
        return make_call_record(**values)

    def test_requested_effective_and_observed_values_stay_distinct(self):
        record = self.record(requested_timeout_seconds=240, effective_timeout_seconds=240)
        self.assertEqual(record["requested"], {
            "model": "codex-default",
            "effort": "high",
            "timeout_seconds": 240,
        })
        self.assertEqual(record["effective"], {"timeout_seconds": 240})
        self.assertEqual(record["observed"]["elapsed_ms"], 27)
        self.assertEqual(record["observed"]["executor"], {
            "kind": "codex-cli",
            "version": "0.162.1",
            "status": "observed",
            "source": "codex --version",
        })

    def test_records_accept_timeouts_up_to_the_limit(self):
        record = self.record(requested_timeout_seconds=7200, effective_timeout_seconds=7200)
        self.assertEqual(validate_call_record(record, stage="analyze"), record)
        for name in ("requested_timeout_seconds", "effective_timeout_seconds"):
            with self.subTest(name=name), self.assertRaises(RuntimeProfileError):
                self.record(**{name: 7201})

    def test_unavailable_provider_observations_are_not_filled_from_requested_values(self):
        record = self.record()
        self.assertEqual(record["requested"]["model"], "codex-default")
        self.assertEqual(record["requested"]["effort"], "high")
        self.assertEqual(record["observed"]["provider_model"], {
            "status": "unobserved", "value": None, "source": None
        })
        self.assertEqual(record["observed"]["provider_effort"], {
            "status": "unobserved", "value": None, "source": None
        })

    def test_worker_and_reviewer_records_remain_separate(self):
        worker = self.record(role="worker")
        reviewer = self.record(role="reviewer", stage="implement", elapsed_ms=91)
        self.assertEqual([item["role"] for item in (worker, reviewer)], ["worker", "reviewer"])
        self.assertEqual(reviewer["stage"], "implement")
        self.assertEqual(reviewer["observed"]["elapsed_ms"], 91)

    def test_issue_triage_is_allowed_only_as_bounded_call_record_metadata(self):
        for role in ("worker", "reviewer"):
            with self.subTest(role=role):
                record = self.record(stage="issue_triage", role=role)
                self.assertEqual(validate_call_record(record, stage="issue_triage"), record)
                self.assertEqual(project_call_records([record], stage="issue_triage"), [record])
                with self.assertRaises(RuntimeProfileError):
                    validate_call_record(record, stage="graph")
                with self.assertRaises(RuntimeProfileError):
                    validate_timeout_overrides({("issue_triage", role): 180})

    def test_call_records_still_reject_unknown_stages_and_roles(self):
        with self.assertRaises(RuntimeProfileError):
            self.record(stage="unknown_stage")
        with self.assertRaises(RuntimeProfileError):
            self.record(role="unknown_role")
        with self.assertRaises(RuntimeProfileError):
            validate_timeout_overrides({("unknown_stage", "worker"): 180})

    def test_timeout_requires_an_observed_duration_and_outcome_is_bounded(self):
        with self.assertRaises(RuntimeProfileError):
            self.record(elapsed_ms=None, outcome="timed_out")
        with self.assertRaises(RuntimeProfileError):
            self.record(outcome="BLOCK")

    def test_record_validation_rejects_untrusted_and_unobserved_value_injection(self):
        base = self.record()
        cases = []
        malformed_stage = copy.deepcopy(base)
        malformed_stage["stage"] = []
        cases.append(malformed_stage)
        malformed_provider = copy.deepcopy(base)
        malformed_provider["observed"]["provider_model"]["value"] = "codex-default"
        cases.append(malformed_provider)
        malformed_version = copy.deepcopy(base)
        malformed_version["observed"]["executor"]["version"] = "0.162.2"
        cases.append(malformed_version)
        extra = copy.deepcopy(base)
        extra["prompt"] = "must not persist"
        cases.append(extra)
        for value in cases:
            with self.subTest(value=value), self.assertRaises(RuntimeProfileError):
                validate_call_record(value)

    def test_codex_records_accept_the_overridable_efforts_and_state_loads_them(self):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                record = self.record(requested_effort=effort)
                self.assertEqual(record["requested"]["effort"], effort)
                Store._validate_runtime_history([record], record["stage"])
        with self.assertRaises(RuntimeProfileError):
            self.record(requested_effort="minimal")

    def test_a_run_recorded_at_max_stays_readable_after_it_resumes_at_the_default(self):
        history = [self.record(requested_effort="max"), self.record()]
        self.assertEqual([item["requested"]["effort"] for item in history], ["max", "high"])
        Store._validate_runtime_history(history, "analyze")

    def test_records_of_earlier_codex_releases_stay_readable(self):
        earlier = self.record(requested_model="gpt-6-luna")
        self.assertEqual(validate_call_record(earlier, stage="analyze"), earlier)
        self.assertEqual(project_call_records([earlier], stage="analyze"), [earlier])
        with self.assertRaises(RuntimeProfileError):
            self.record(requested_model="gpt-6-sol")

    def test_executor_records_cannot_mix_values_of_two_runtimes(self):
        claude = {
            "executor_kind": "claude-code",
            "executor_version": "2.1.351",
            "executor_version_source": "claude --version",
        }
        record = self.record(**claude)
        self.assertEqual(record["requested"]["model"], "claude-opus-5-5")
        self.assertEqual(validate_call_record(record), record)
        for change in (
            {"requested_model": "codex-default"},
            {"requested_model": "gpt-6-luna"},
            {"executor_version": "0.162.1"},
            {"executor_version": "2.1.350"},
            {"executor_version": "3.0.0"},
            {"executor_version_source": "codex --version"},
            {"executor_kind": "codex-cli"},
            {"executor_kind": "other"},
            {"provider_model_status": "observed", "provider_model": "claude-opus-5-5",
             "provider_model_source": "codex JSONL events"},
            {"provider_model_status": "observed", "provider_model": "codex-default",
             "provider_model_source": "claude stream-json events"},
        ):
            with self.subTest(change=change), self.assertRaises(RuntimeProfileError):
                self.record(**{**claude, **change})

    def test_projection_drops_invalid_or_wrong_stage_records(self):
        valid = self.record()
        other_stage = self.record(stage="verify")
        projected = project_call_records([valid, other_stage, {"prompt": "secret"}], stage="analyze")
        self.assertEqual(projected, [valid])
        self.assertEqual(project_call_records({"not": "a list"}), [])
        self.assertEqual(project_call_records([valid] * 17), [])

    def test_timeout_override_policy_accepts_only_known_bounded_settings(self):
        self.assertEqual(validate_timeout_overrides({}), {})
        self.assertEqual(validate_timeout_overrides({("verify", "reviewer"): 600}), {
            ("verify", "reviewer"): 600
        })
        for limits in ({("verify", "worker"): 30, ("verify", "reviewer"): 7200}, {("codekb", "worker"): 7200}):
            self.assertEqual(validate_timeout_overrides(limits), limits)
        for value in (
            {("unknown", "worker"): 180},
            {("verify", "worker"): 1},
            {("verify", "worker"): 29},
            {("verify", "worker"): 7201},
            {("codekb", "worker"): 7201},
            {("verify", "reviewer"): True},
            {"verify:reviewer": 600},
        ):
            with self.subTest(value=value), self.assertRaises(RuntimeProfileError):
                validate_timeout_overrides(value)


if __name__ == "__main__":
    unittest.main()
