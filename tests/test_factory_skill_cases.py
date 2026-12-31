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

    def test_skills_say_how_automatic_repair_sends_data_and_is_turned_off(self):
        for name in ("start", "stage", "issue"):
            text = (ROOT / "plugins/factory/skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("up to three attempts per stage, each making separate worker and reviewer requests", text, name)
            self.assertIn("repeat `--no-auto-repair` on every command that resumes", text, name)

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

    def test_local_drafting_skills_have_non_match_and_missing_consent_cases(self):
        cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
        for skill in ("factory:issue-refine", "factory:knowledge-update"):
            with self.subTest(skill=skill):
                near = [c for c in cases if c.get("near_skill") == skill]
                self.assertTrue(near)
                self.assertTrue(all(c["negative_classification"] == "non_match" for c in near))
                missing = [
                    c for c in cases
                    if c["expected_skill"] == skill
                    and c.get("negative_classification") == "missing_consent"
                ]
                self.assertTrue(missing)
                for case in missing:
                    self.assertIn(
                        "domain_knowledge_applied",
                        case["expected_operation_result"]["forbidden_effects"],
                    )

    def test_packaged_skill_text_keeps_its_consent_boundaries(self):
        """Text check only: it does not observe how a model triggers or acts."""
        required = {
            "issue-refine": (
                "Do not fetch an issue or send data externally without the user's authorization",
                "Wait for the human's answer",
                "ask the person who approved it to run `domain apply",
                "Never run it for them",
                "Do not create issues or start Factory runs automatically",
            ),
            "knowledge-update": (
                "An assistant suggestion, unresolved question, or inferred agreement is not a user decision",
                "Obtain explicit approval of that digest",
                "Never run apply for the user",
                "It does not commit, push or publish",
            ),
        }
        for skill, clauses in required.items():
            text = (ROOT / "plugins/factory/skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            normalized = " ".join(text.split())
            for clause in clauses:
                with self.subTest(skill=skill, clause=clause):
                    self.assertIn(clause, normalized)


if __name__ == "__main__":
    unittest.main()
