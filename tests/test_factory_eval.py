from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "factory_evaluation_cases.json"
SCRIPT = ROOT / "scripts" / "factory_eval.py"
CORPUS_RELPATH = Path("tests/fixtures/factory_evaluation_cases.json")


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

        for verdict in (None, "MAYBE", ["PASS"]):
            malformed = copy.deepcopy(observation)
            attempt = malformed["cases"][0]["attempts"][0]
            del attempt["verdict"]
            if verdict is not None:
                attempt["verdict"] = verdict
            with self.subTest(verdict=verdict), self.assertRaises(self.evaluator.EvaluationError):
                self.evaluator.evaluate(self.corpus_document, malformed)

    def test_missed_defects_are_visible_beside_a_high_score(self):
        def report(verdict):
            cases = []
            for case in self.corpus_document["cases"]:
                attempts = copy.deepcopy(case["fixture_attempts"])
                for attempt in attempts:
                    attempt["verdict"] = verdict or attempt["verdict"]
                cases.append({"case_id": case["case_id"], "attempts": attempts})
            return self.evaluator.evaluate(self.corpus_document, {
                "schema_version": 1, "source_kind": "model_observation", "run_id": "r",
                "provider": "p", "model": "m", "cases": cases})["model_observation"]

        always_pass = report("PASS")
        self.assertGreater(always_pass["score"]["percent"], 90)
        self.assertEqual(always_pass["verdict_outcomes"]["defects_detected"], 0)
        self.assertEqual(always_pass["verdict_outcomes"]["defects_missed"], 2)
        always_block = report("BLOCK")["verdict_outcomes"]
        self.assertEqual((always_block["defects_missed"], always_block["false_blocks"]), (0, 5))
        self.assertEqual(report(None)["verdict_outcomes"]["defects_missed"], 0)

    def test_fields_that_would_be_dropped_are_refused(self):
        def observation():
            return {"schema_version": 1, "source_kind": "model_observation", "run_id": "r", "provider": "p",
                    "model": "m", "cases": [
                        {"case_id": case["case_id"], "attempts": copy.deepcopy(case["fixture_attempts"])}
                        for case in self.corpus_document["cases"]]}

        self.evaluator.evaluate(self.corpus_document, observation())
        for place in (lambda d: d, lambda d: d["cases"][0], lambda d: d["cases"][0]["attempts"][0]):
            changed = observation()
            place(changed)["cost_usd"] = 1
            with self.assertRaisesRegex(self.evaluator.EvaluationError, "would drop"):
                self.evaluator.evaluate(self.corpus_document, changed)

    def test_cli_defaults_to_fixture_only_and_marks_model_results_not_supplied(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = self.evaluator.main([])
        self.assertEqual(result, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["fixture_baseline"]["score"]["percent"], 100.0)
        self.assertEqual(report["model_observation"]["status"], "not_supplied")
        self.assertIsNone(report["model_observation"]["score"])
        self.assertEqual(report["corpus_identity"]["pinned"], False)
        self.assertIsNone(report["corpus_identity"]["source_commit"])

    def test_source_commit_pins_the_exact_default_corpus_blob(self):
        fixture_bytes = FIXTURE.read_bytes()
        commit = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = self.evaluator.main(["--source-commit", commit])

        report = json.loads(stdout.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(
            report["corpus_identity"],
            {
                "pinned": True,
                "source_commit": commit,
                "fixture_path": CORPUS_RELPATH.as_posix(),
                "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
            },
        )
        self.assertEqual(report["fixture_baseline"]["score"]["percent"], 100.0)

    def test_custom_cases_are_explicitly_unpinned(self):
        fixture_bytes = FIXTURE.read_bytes()
        with tempfile.TemporaryDirectory(prefix="factory-eval-custom-") as temporary:
            cases_path = Path(temporary) / "custom-cases.json"
            cases_path.write_bytes(fixture_bytes)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = self.evaluator.main(["--cases", str(cases_path)])

        report = json.loads(stdout.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(
            report["corpus_identity"],
            {
                "pinned": False,
                "source_commit": None,
                "fixture_path": "custom --cases input",
                "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
            },
        )

    def test_source_commit_rejects_bad_revision_and_changed_fixture_bytes(self):
        fixture_bytes = FIXTURE.read_bytes()
        with tempfile.TemporaryDirectory(prefix="factory-eval-pinned-") as temporary:
            changed_fixture = Path(temporary) / "factory_evaluation_cases.json"
            changed_fixture.write_bytes(fixture_bytes + b" ")
            commit = subprocess.run(
                ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            with patch.object(self.evaluator, "DEFAULT_CASES", changed_fixture):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    bad_revision_result = self.evaluator.main(["--source-commit", "not-a-full-sha"])
                self.assertEqual(bad_revision_result, 2)
                self.assertIn("full 40- or 64-character", stderr.getvalue())

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    changed_fixture_result = self.evaluator.main(["--source-commit", commit])
                self.assertEqual(changed_fixture_result, 2)
                self.assertIn("does not match the pinned commit blob", stderr.getvalue())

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
