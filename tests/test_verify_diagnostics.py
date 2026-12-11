import math
import unittest

from factory import cli, preview, workflow


class VerifyDiagnosticProjectionTests(unittest.TestCase):
    def test_diagnostic_pairs_are_fixed_and_malformed_types_are_ignored(self):
        self.assertEqual(
            preview.safe_diagnostic_fields(
                {"diagnostic_status": "reported", "diagnostic_id": "timeout"}
            ),
            {"diagnostic_status": "reported", "diagnostic_id": "timeout"},
        )
        self.assertEqual(
            preview.safe_diagnostic_fields(
                {"diagnostic_status": "reported", "diagnostic_id": "arbitrary"}
            ),
            {},
        )
        self.assertEqual(
            preview.safe_diagnostic_fields(
                {"diagnostic_status": "reported", "diagnostic_id": "format_mismatch"}
            ),
            {"diagnostic_status": "reported", "diagnostic_id": "format_mismatch"},
        )
        for status, identifier in (
            ([], "timeout"),
            ({"raw": "value"}, "timeout"),
            ("reported", []),
            ("reported", {"raw": "value"}),
        ):
            with self.subTest(status=status, identifier=identifier):
                self.assertEqual(
                    preview.safe_diagnostic_fields(
                        {"diagnostic_status": status, "diagnostic_id": identifier}
                    ),
                    {},
                )

    def test_metadata_preserves_absent_vs_null_and_bounds_large_values(self):
        self.assertNotIn("exit_code", preview.safe_check_metadata({}))
        self.assertEqual(
            preview.safe_check_metadata({"exit_code": None}), {"exit_code": None}
        )
        huge = 10**10_000
        projected = preview.safe_check_metadata(
            {
                "exit_code": True,
                "timed_out": 1,
                "duration_seconds": huge,
                "stdout_bytes": huge,
                "stderr_bytes": -1,
                "stdout_truncated": False,
                "stderr_truncated": "false",
                "unknown": "must not escape",
            }
        )
        self.assertEqual(
            projected,
            {
                "duration_seconds": preview.MAX_REPORTED_CHECK_SECONDS,
                "stdout_bytes": preview.MAX_REPORTED_CHECK_BYTES,
                "stdout_truncated": False,
            },
        )
        self.assertEqual(
            preview.safe_check_metadata(
                {"duration_seconds": math.inf, "stdout_bytes": True}
            ),
            {},
        )

    def test_safe_status_exposes_only_valid_diagnostics_and_bounded_metadata(self):
        value = {
            "checks": {
                "verify": [
                    {
                        "id": "test:lint",
                        "category": "static",
                        "passed": False,
                        "diagnostic_status": "absent",
                        "diagnostic_id": "no_diagnostic",
                        "exit_code": 7,
                        "timed_out": False,
                        "stdout": "private raw output",
                        "stderr": "private exception detail",
                    },
                    {
                        "id": "test:unsafe",
                        "diagnostic_status": {"raw": "detail"},
                        "diagnostic_id": ["unsafe"],
                        "duration_seconds": 10**10_000,
                    },
                ]
            }
        }
        projected = cli._safe_status(value)
        checks = projected["checks"]["verify"]
        self.assertEqual(
            checks[0],
            {
                "id": "test:lint",
                "category": "static",
                "passed": False,
                "exit_code": 7,
                "timed_out": False,
                "diagnostic_status": "absent",
                "diagnostic_id": "no_diagnostic",
            },
        )
        self.assertEqual(
            checks[1],
            {
                "id": "test:unsafe",
                "duration_seconds": preview.MAX_REPORTED_CHECK_SECONDS,
            },
        )
        serialized = str(projected)
        self.assertNotIn("private raw output", serialized)
        self.assertNotIn("private exception detail", serialized)
        self.assertNotIn("raw", serialized)


class ConditionSpecificCheckDiagnosticTests(unittest.TestCase):
    @staticmethod
    def recipe(*, diagnostic_ids=None):
        check = {
            "id": "condition-check",
            "category": "acceptance",
            "description": "Check for one approved condition.",
            "argv": ["python3", "-I", "-c", "pass"],
        }
        if diagnostic_ids is not None:
            check["diagnostic_ids"] = diagnostic_ids
        return {
            "version": 1,
            "image": "python:3.12-slim",
            "argv": [
                "python3",
                "-I",
                "-m",
                "http.server",
                "8765",
                "--bind",
                "127.0.0.1",
                "--directory",
                "/workspace",
            ],
            "port": 8765,
            "health_path": "/",
            "checks": [check],
        }

    @staticmethod
    def run_check(normalized_recipe, result):
        deployment = preview.PreviewDeployment.__new__(preview.PreviewDeployment)
        deployment._closed = False
        deployment.container_id = "fixture"
        deployment.recipe = normalized_recipe
        deployment._docker = lambda *args, **kwargs: result
        return deployment.run_checks()[0]

    @staticmethod
    def result(
        *,
        returncode=7,
        timed_out=False,
        stdout="",
        stderr="",
        stdout_bytes=None,
        stderr_bytes=None,
        stdout_truncated=False,
        stderr_truncated=False,
    ):
        return {
            "returncode": returncode,
            "timed_out": timed_out,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_bytes": len(stdout.encode("utf-8")) if stdout_bytes is None else stdout_bytes,
            "stderr_bytes": len(stderr.encode("utf-8")) if stderr_bytes is None else stderr_bytes,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "duration_seconds": 0.01,
        }

    def test_same_check_and_exit_code_report_distinct_enabled_conditions(self):
        normalized = preview.normalize_recipe(
            self.recipe(diagnostic_ids=["missing_expected_field", "format_mismatch"])
        )
        self.assertEqual(
            normalized["checks"][0]["diagnostic_ids"],
            ["format_mismatch", "missing_expected_field"],
        )
        first = self.run_check(
            normalized,
            self.result(stdout="factory-diagnostic:format_mismatch\n"),
        )
        second = self.run_check(
            normalized,
            self.result(stderr="factory-diagnostic:missing_expected_field\n"),
        )
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["exit_code"], second["exit_code"])
        self.assertEqual(
            (first["diagnostic_status"], first["diagnostic_id"]),
            ("reported", "format_mismatch"),
        )
        self.assertEqual(
            (second["diagnostic_status"], second["diagnostic_id"]),
            ("reported", "missing_expected_field"),
        )
        for result in (first, second):
            self.assertNotIn("stdout", result)
            self.assertNotIn("stderr", result)
            self.assertNotIn("factory-diagnostic:", str(result))

    def test_known_but_unapproved_and_unknown_markers_are_suppressed(self):
        legacy = preview.normalize_recipe(self.recipe())
        self.assertNotIn("diagnostic_ids", legacy["checks"][0])
        known_unapproved = self.run_check(
            legacy,
            self.result(stdout="factory-diagnostic:format_mismatch\n"),
        )
        unknown = self.run_check(
            preview.normalize_recipe(self.recipe(diagnostic_ids=["format_mismatch"])),
            self.result(stdout="factory-diagnostic:raw_condition_4831\n"),
        )
        for result in (known_unapproved, unknown):
            self.assertEqual(
                (result["diagnostic_status"], result["diagnostic_id"]),
                ("suppressed", "diagnostic_suppressed"),
            )
            self.assertNotIn("factory-diagnostic:", str(result))

    def test_mixed_malformed_or_truncated_markers_are_suppressed(self):
        normalized = preview.normalize_recipe(
            self.recipe(diagnostic_ids=["format_mismatch"])
        )
        failures = [
            self.result(stdout="factory-diagnostic:format_mismatch\nextra"),
            self.result(
                stdout="factory-diagnostic:format_mismatch\n",
                stderr="extra output",
            ),
            self.result(
                stdout="factory-diagnostic:format_mismatch\n",
                stdout_bytes=1,
            ),
            self.result(
                stdout="factory-diagnostic:format_mismatch\n",
                stdout_truncated=True,
            ),
            self.result(
                stdout="factory-diagnostic:format_mismatch\n",
                stderr_bytes=1,
            ),
            self.result(
                stdout="\udcff",
                stdout_bytes=1,
            ),
            self.result(
                returncode=-9,
                timed_out=True,
                stdout="factory-diagnostic:format_mismatch\n",
            ),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                result = self.run_check(normalized, failure)
                self.assertEqual(
                    (result["diagnostic_status"], result["diagnostic_id"]),
                    ("suppressed", "diagnostic_suppressed"),
                )
                self.assertNotIn("factory-diagnostic:", str(result))

    def test_recipe_rejects_non_product_diagnostic_ids(self):
        for invalid in (
            ["invented_condition"],
            ["format_mismatch", "format_mismatch"],
            [],
            [[], "format_mismatch"],
            "format_mismatch",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(preview.PreviewError):
                preview.normalize_recipe(self.recipe(diagnostic_ids=invalid))

    def test_legacy_empty_output_still_reports_exit_code(self):
        normalized = preview.normalize_recipe(self.recipe())
        result = self.run_check(normalized, self.result())
        self.assertEqual(
            (result["diagnostic_status"], result["diagnostic_id"]),
            ("reported", "exit_nonzero"),
        )

    def test_condition_id_is_persistable_and_publicly_projected(self):
        normalized = preview.normalize_recipe(
            self.recipe(diagnostic_ids=["format_mismatch"])
        )
        result = {
            "id": "condition-check",
            "category": "acceptance",
            "description": "fixture",
            "passed": False,
            "exit_code": 7,
            "timed_out": False,
            "stdout_bytes": len("factory-diagnostic:format_mismatch\n"),
            "stderr_bytes": 0,
            "stdout_truncated": False,
            "stderr_truncated": False,
            "diagnostic_status": "reported",
            "diagnostic_id": "format_mismatch",
        }
        checks, _coverage = workflow.Factory._check_coverage(
            {"criteria": []}, normalized, [result]
        )
        persisted = next(item for item in checks if item["id"] == "test:condition-check")
        self.assertEqual(
            (persisted["diagnostic_status"], persisted["diagnostic_id"]),
            ("reported", "format_mismatch"),
        )
        projected = cli._safe_status({"checks": {"verify": [persisted]}})
        public = projected["checks"]["verify"][0]
        self.assertEqual(
            (public["diagnostic_status"], public["diagnostic_id"]),
            ("reported", "format_mismatch"),
        )


if __name__ == "__main__":
    unittest.main()
