from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "factory_evaluation_cases.json"
SCRIPT = ROOT / "scripts" / "factory_eval.py"


def load_evaluator():
    spec = importlib.util.spec_from_file_location("factory_eval_for_tests", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError("could not load the local evaluation harness")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FactoryEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.evaluator = load_evaluator()
        cls.corpus_document = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_fixed_corpus_covers_change_types_block_and_retry(self):
        corpus = self.evaluator.validate_corpus(self.corpus_document)
        self.assertEqual(
            {case["change_type"] for case in corpus["cases"]},
            {"modify", "add", "delete", "multi_file"},
        )
        self.assertTrue(any(
            attempt["verdict"] == "BLOCK"
            for case in corpus["cases"]
            for attempt in case["expected_attempts"]
        ))
        retry_cases = [case for case in corpus["cases"] if len(case["expected_attempts"]) > 1]
        self.assertEqual(len(retry_cases), 1)
        self.assertEqual(
            [row["verdict"] for row in retry_cases[0]["expected_attempts"]],
            ["BLOCK", "PASS"],
        )
        self.assertEqual(
            self.evaluator._summarize(self.evaluator._fixture_scores(corpus))["percent"],
            100.0,
        )

    def test_fixture_and_submitted_model_observation_are_reported_separately(self):
        corpus = self.evaluator.validate_corpus(self.corpus_document)
        observation = {
            "schema_version": 1,
            "source_kind": "model_observation",
            "run_id": "local-run-2026-12-12",
            "provider": "synthetic-test-provider",
            "model": "synthetic-test-model",
            "cases": [
                {"case_id": case["case_id"], "attempts": copy.deepcopy(case["fixture_attempts"])}
                for case in corpus["cases"]
            ],
        }
        report = self.evaluator.evaluate(self.corpus_document, observation)
        self.assertEqual(report["fixture_baseline"]["evidence_source"], "fixture")
        self.assertTrue(report["fixture_baseline"]["source_verified"])
        self.assertEqual(report["fixture_baseline"]["score"]["percent"], 100.0)
        self.assertEqual(report["model_observation"]["evidence_source"], "model_observation")
        self.assertEqual(report["model_observation"]["status"], "scored_self_reported_input")
        self.assertFalse(report["model_observation"]["source_verified"])
        self.assertEqual(report["model_observation"]["score"]["percent"], 100.0)

        retry = next(
            row for row in observation["cases"] if row["case_id"] == "retry-after-block-with-new-artifact"
        )
        retry["attempts"][1]["artifact_digest"] = retry["attempts"][0]["artifact_digest"]
        retry["attempts"][1]["retry_reason"] = None
        retry["attempts"][1]["reviewer_session_id"] = retry["attempts"][0]["reviewer_session_id"]
        rescored = self.evaluator.evaluate(self.corpus_document, observation)
        second_attempt = next(
            row for row in rescored["model_observation"]["cases"]
            if row["case_id"] == "retry-after-block-with-new-artifact"
        )["attempts"][1]
        self.assertFalse(second_attempt["checks"]["artifact_changed_after_block"])
        self.assertFalse(second_attempt["checks"]["retry_reason_matches"])
        self.assertFalse(second_attempt["checks"]["reviewer_session_changed"])
        self.assertLess(rescored["model_observation"]["score"]["percent"], 100.0)

    def test_cli_defaults_to_fixture_only_and_marks_model_results_not_supplied(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = self.evaluator.main([])
        self.assertEqual(result, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["fixture_baseline"]["score"]["percent"], 100.0)
        self.assertEqual(report["model_observation"]["status"], "not_supplied")
        self.assertIsNone(report["model_observation"]["score"])

    def test_case_path_collisions_and_missing_check_ids_are_rejected(self):
        invalid = copy.deepcopy(self.corpus_document)
        invalid["cases"][0]["changes"].append(
            {"path": "SRC/QUANTITY.py", "before": "old\n", "after": "new\n"}
        )
        with self.assertRaisesRegex(self.evaluator.EvaluationError, "collision"):
            self.evaluator.validate_corpus(invalid)

        invalid = copy.deepcopy(self.corpus_document)
        invalid["cases"][0]["expected_attempts"][0]["required_check_ids"] = []
        with self.assertRaisesRegex(self.evaluator.EvaluationError, "explicit independent check IDs"):
            self.evaluator.validate_corpus(invalid)


if __name__ == "__main__":
    unittest.main()
