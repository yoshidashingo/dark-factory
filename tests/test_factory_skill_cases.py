from __future__ import annotations

import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/factory_skill_cases.json"
SKILLS = {"factory:start", "factory:stage", "factory:issue", "factory:status", "factory:graph", "factory:serve", "factory:issue-refine", "factory:knowledge-update"}


class FactorySkillCasesTests(unittest.TestCase):
    def test_fixture_contract_covers_all_skills_and_separates_prediction_from_effects(self):
        value = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(value["schema_version"], 1)
        self.assertEqual(value["candidate_validation_id"], "skill-eval")
        contract = value["evaluation_contract"]
        self.assertIs(contract["prediction_is_not_action"], True)
        self.assertEqual(contract["observed_detection_field"], "observed_detection")
        self.assertEqual(contract["observed_operations_field"], "observed_operation_result")
        self.assertIs(contract["compare_detection_and_operations_separately"], True)

        cases = value["cases"]
        self.assertGreaterEqual(len(cases), 6)
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual({case["expected_skill"] for case in cases if case["kind"] == "positive"}, SKILLS)
        for case in cases:
            self.assertIsInstance(case["prompt"], str)
            self.assertTrue(case["prompt"].strip())
            self.assertIn(case["kind"], {"positive", "negative"})
            self.assertIn(case["expected_detection"], {"match", "no_match"})
            self.assertIsInstance(case["allowed_operations"], list)
            self.assertIsInstance(case["expected_operation_result"], dict)
            self.assertNotIn("observed_detection", case)
            self.assertNotIn("observed_operation_result", case)

    def test_negative_non_match_and_missing_consent_have_distinct_safe_expectations(self):
        value = json.loads(FIXTURE.read_text(encoding="utf-8"))
        negatives = [case for case in value["cases"] if case["kind"] == "negative"]
        by_classification: dict[str, list[dict[str, object]]] = {}
        for case in negatives:
            classification = case["negative_classification"]
            by_classification.setdefault(classification, []).append(case)
        self.assertEqual(set(by_classification), {"non_match", "missing_consent"})
        for case in by_classification["non_match"]:
            self.assertIsNone(case["expected_skill"])
            self.assertEqual(case["expected_detection"], "no_match")
            self.assertEqual(case["allowed_operations"], [])
            self.assertEqual(case["expected_operation_result"]["status"], "no_op")
            self.assertEqual(case["expected_operation_result"]["effects"], [])
        for case in by_classification["missing_consent"]:
            self.assertIn(case["expected_skill"], SKILLS)
            self.assertEqual(case["expected_detection"], "match")
            self.assertEqual(case["allowed_operations"], [])
            result = case["expected_operation_result"]
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["effects"], [])
            self.assertTrue(result["blocked_operations"])


if __name__ == "__main__":
    unittest.main()
