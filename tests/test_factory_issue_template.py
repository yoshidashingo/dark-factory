from __future__ import annotations

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / ".github/ISSUE_TEMPLATE/requirements.yml"
FIXTURE = ROOT / "tests/fixtures/factory_issue_template_cases.json"


def parse_form_fields(text: str) -> dict[str, dict[str, str | bool]]:
    """Read the small, explicit subset of GitHub Issue Form YAML used here."""
    if not text.startswith("name:") or "\nbody:\n" not in text:
        raise ValueError("Issue Form header or body is missing")
    fields: dict[str, dict[str, str | bool]] = {}
    blocks = re.split(r"(?m)^  - type: ", text)[1:]
    for block in blocks:
        lines = block.splitlines()
        kind = lines[0].strip()
        field_id = re.search(r"(?m)^    id: ([a-z0-9_]+)$", block)
        required = re.search(r"(?m)^      required: (true|false)$", block)
        if field_id is None:
            continue  # Markdown helper section, not an answer field.
        if kind not in {"input", "textarea", "dropdown"} or required is None:
            raise ValueError(f"Invalid form field block: {field_id.group(1)}")
        if field_id.group(1) in fields:
            raise ValueError(f"Duplicate form field id: {field_id.group(1)}")
        fields[field_id.group(1)] = {"type": kind, "required": required.group(1) == "true"}
    return fields


def answers_are_valid(answers: dict[str, object], fields: dict[str, dict[str, str | bool]]) -> bool:
    for field_id, definition in fields.items():
        if definition["required"] and not str(answers.get(field_id, "")).strip():
            return False
    return True


class FactoryIssueTemplateTests(unittest.TestCase):
    def test_required_form_fields_cover_scope_evidence_tests_and_hold_conditions(self):
        fields = parse_form_fields(TEMPLATE.read_text(encoding="utf-8"))
        required = {field_id for field_id, definition in fields.items() if definition["required"]}
        self.assertTrue({
            "target",
            "current_behavior",
            "expected_behavior",
            "acceptance_criteria",
            "out_of_scope",
            "source_commit",
            "test_status",
            "test_details",
            "hold_conditions",
        }.issubset(required))
        self.assertEqual(fields["test_status"]["type"], "dropdown")
        template = TEMPLATE.read_text(encoding="utf-8")
        for option in ("実施済み", "未実施", "試験なし", "未確認"):
            self.assertIn(f"        - {option}", template)

    def test_local_minimal_and_invalid_issue_fixtures_parse_against_required_fields(self):
        fields = parse_form_fields(TEMPLATE.read_text(encoding="utf-8"))
        cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
        outcomes = {}
        for case in cases:
            outcomes[case["id"]] = answers_are_valid(case["answers"], fields)
        self.assertEqual(outcomes["minimal-complete"], True)
        self.assertEqual(outcomes["missing-acceptance-evidence"], False)


if __name__ == "__main__":
    unittest.main()
