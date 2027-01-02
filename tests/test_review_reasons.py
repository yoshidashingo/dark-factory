"""Stage-specific review reason contract tests."""

from __future__ import annotations

import hashlib
import contextlib
import copy
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from factory import agents, cli, risk, workflow
from factory.agents import AgentResponseContractError
from factory.sources import Repository
from factory.state import (
    SPEC_REPAIR_GAP_KINDS,
    STAGES,
    StateError,
    spec_acceptance_mapping_projection,
)
import test_worker_refusal as refusal
from test_workflow import skips_premise_check, stops_at_a_block


_ISSUE = {
    "number": 7,
    "url": "https://github.com/example/project/issues/7",
    "state": "OPEN",
    "repository": "example/project",
    "title": "Fixture issue",
    "body": "",
}
_IMAGE = "sha256:defc416e30ac8d460653bf04736f88ec608448d463a9bd1f75a1ecc1ee091b8c"



def _prior_block_resolution(data, verdict):
    """Resolve a previous reviewer BLOCK the way a fixture reviewer would."""
    obligation = data.get("prior_block_obligation") if isinstance(data, dict) else None
    if not isinstance(obligation, dict):
        return None
    cleared = verdict == "PASS"
    return {
        "reason_code": obligation["reason_code"],
        "disposition": "resolved" if cleared else "unresolved",
        "evidence": "fixture prior BLOCK disposition",
        "feedback": [
            {
                "id": identifier,
                "disposition": "cleared" if cleared else "unresolved",
                "evidence": "fixture feedback disposition",
            }
            for identifier in obligation["feedback_ids"]
        ],
    }

class FixedReviewAgent:
    def __init__(self, verdict: str, reason_code: str, feedback_ids: list[str] | None = None):
        self.verdict = verdict
        self.reason_code = reason_code
        self.feedback_ids = list(feedback_ids or [])
        self.sequence = 0
        self.calls: list[tuple[str, str]] = []
        self.instructions: dict[str, str] = {}
        self.schemas: dict[str, dict[str, Any]] = {}
        self.data: dict[str, Any] = {}

    def respond(self, stage: str, role: str, instructions: str, data: Any, schema: dict[str, Any]):
        self.calls.append((stage, role))
        self.sequence += 1
        self.instructions[stage] = instructions
        self.schemas[stage] = schema
        self.data[stage] = data
        response = {
            "verdict": self.verdict,
            "evidence": ["fixture"],
            "reason_code": self.reason_code,
            "feedback_ids": list(self.feedback_ids),
        }
        if "repair_findings" in schema.get("properties", {}):
            response["repair_findings"] = []
        if "prior_block_resolution" in schema.get("properties", {}):
            response["prior_block_resolution"] = _prior_block_resolution(data, response["verdict"])
        return (
            response,
            {"session_id": f"review-{stage}-{self.sequence}"},
        )


class IssueAdoptionFixtureAgent:
    """Synthetic worker and independent reviewer for stage-entry tests."""

    def __init__(self) -> None:
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        if stage != "issue_triage":
            raise AssertionError(f"unexpected stage: {stage}")
        self.sequence += 1
        metadata = {"session_id": f"issue-intake-fixture-{self.sequence}"}
        if role == "worker":
            return (
                {
                    "decision": "adopt",
                    "rationale": "The synthetic issue scope is bounded and testable.",
                    "reasons": ["The selected fixture request has observable acceptance."],
                    "dependencies": [],
                    "estimate_minutes": 30,
                    "reconsideration": "Revisit if the synthetic issue input changes.",
                },
                metadata,
            )
        return (
            {
                "verdict": "PASS",
                "decision": "adopt",
                "rationale": "The independent synthetic reviewer checked the selected input.",
            },
            metadata,
        )


class EmptyAcceptanceSpecAgent(FixedReviewAgent):
    def respond(
        self, stage: str, role: str, instructions: str, data: Any, schema: dict[str, Any]
    ):
        if role != "worker":
            return super().respond(stage, role, instructions, data, schema)
        self.calls.append((stage, role))
        requirement_id = data["requirements"]["items"][0]["id"]
        return (
            {
                "summary": "A draft without an acceptance check.",
                "criteria": [
                    {
                        "id": "AC-001",
                        "requirement_id": requirement_id,
                        "given": "fixture",
                        "when": "fixture",
                        "then": "fixture",
                        "check_ids": [],
                    }
                ],
                "lean": {
                    "decision": "not_applicable",
                    "property": "fixture",
                    "scope": "fixture",
                    "rationale": "fixture",
                },
            },
            {"session_id": "spec-worker"},
        )


class SpecRepairAgent:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.inputs: list[dict[str, Any]] = []
        self.instructions: list[str] = []
        self.schemas: list[dict[str, Any]] = []

    def respond(self, stage: str, role: str, instructions: str, data: Any, schema: dict[str, Any]):
        if stage != "spec":
            raise AssertionError(f"unexpected stage: {stage}")
        self.calls.append((stage, role))
        if role == "worker":
            self.inputs.append(copy.deepcopy(data))
            self.instructions.append(instructions)
            self.schemas.append(copy.deepcopy(schema))
            check_ids = (
                [item["id"] for item in data["configured_acceptance_checks"]]
                if data["acceptance_mapping_status"] == "evaluated"
                else []
            )
            criteria = [
                {
                    "id": f"AC-{index:03d}",
                    "requirement_id": item["id"],
                    "given": f"The fixture is configured for {item['text']}",
                    "when": "The behavior described by this requirement is exercised",
                    "then": f"The observable result satisfies {item['text']}",
                    "check_ids": check_ids,
                }
                for index, item in enumerate(data["requirements"]["items"], start=1)
            ]
            return (
                {
                    "summary": "Fixture specification with one observable criterion per requirement.",
                    "criteria": criteria,
                    "lean": {
                        "decision": "not_applicable",
                        "property": "The fixture's requirement mapping is covered.",
                        "scope": "Local synthetic acceptance criteria.",
                        "rationale": "The fixture does not need a formal proof.",
                    },
                },
                {"session_id": f"spec-worker-{len(self.inputs)}"},
            )
        if role == "reviewer":
            self.instructions.append(instructions)
            response = {
                "verdict": "PASS",
                "evidence": ["Every approved fixture requirement has a concrete criterion."],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            if "prior_block_resolution" in schema.get("properties", {}):
                response["prior_block_resolution"] = _prior_block_resolution(data, response["verdict"])
            return (
                response,
                {"session_id": f"spec-reviewer-{len(self.calls)}"},
            )
        raise AssertionError(f"unexpected role: {role}")


class StructuredSpecRepairFlowAgent:
    """Synthetic worker and independent reviewer for recipe-bound spec retries."""

    def __init__(
        self,
        *,
        findings_by_review: list[list[dict[str, Any]]],
        feedback_ids_by_review: list[list[str]],
        verdicts: list[str] | None = None,
        candidate_counts: list[int] | None = None,
        worker_failures: set[int] | None = None,
    ) -> None:
        self.session_namespace = f"synthetic-spec-{id(self):x}"
        self.findings_by_review = copy.deepcopy(findings_by_review)
        self.feedback_ids_by_review = copy.deepcopy(feedback_ids_by_review)
        self.verdicts = list(verdicts or ["BLOCK"] * len(findings_by_review))
        self.candidate_counts = list(candidate_counts or [9, 18, 9])
        self.worker_failures = set(worker_failures or ())
        self.worker_inputs: list[dict[str, Any]] = []
        self.worker_instructions: list[str] = []
        self.worker_sessions: list[str] = []
        self.reviewer_sessions: list[str] = []
        self.candidate_artifacts: list[dict[str, Any]] = []

    def respond(
        self,
        stage: str,
        role: str,
        instructions: str,
        data: Any,
        schema: dict[str, Any],
    ):
        if stage != "spec":
            raise AssertionError(f"unexpected stage: {stage}")
        if role == "worker":
            attempt = len(self.worker_inputs) + 1
            self.worker_inputs.append(copy.deepcopy(data))
            self.worker_instructions.append(instructions)
            if attempt in self.worker_failures:
                raise RuntimeError("synthetic spec worker interruption")
            count = self.candidate_counts[attempt - 1]
            requirement_ids = [item["id"] for item in data["requirements"]["items"]]
            if count == 18:
                mapped_requirement_ids = (
                    [requirement_ids[0]] * 3
                    + [requirement_ids[1]] * 2
                    + [requirement_ids[2]] * 2
                    + [requirement_ids[3]] * 2
                    + [requirement_ids[4]] * 2
                    + [requirement_ids[5]] * 2
                    + [requirement_ids[6]] * 2
                    + [requirement_ids[7]] * 2
                    + [requirement_ids[8]]
                )
            else:
                mapped_requirement_ids = requirement_ids[:count]
            configured_checks = [
                item["id"] for item in data["configured_acceptance_checks"]
            ]
            criteria = []
            for index, requirement_id in enumerate(mapped_requirement_ids, start=1):
                criterion_id = f"AC-{index:03d}"
                check_id = (
                    "legacy-save-reset"
                    if attempt == 1 and criterion_id == "AC-002"
                    else configured_checks[(index - 1) % len(configured_checks)]
                )
                criteria.append(
                    {
                        "id": criterion_id,
                        "requirement_id": requirement_id,
                        "given": f"The synthetic fixture selects {requirement_id}.",
                        "when": f"Behavior {criterion_id} is exercised.",
                        "then": f"The visible result records {requirement_id}.",
                        "check_ids": [check_id],
                    }
                )
            artifact = {
                "summary": f"synthetic-candidate-marker-{attempt}",
                "criteria": criteria,
                "lean": {
                    "decision": "not_applicable",
                    "property": "Synthetic requirement mapping.",
                    "scope": "Local fixture only.",
                    "rationale": "No proof is needed for the synthetic fixture.",
                },
            }
            session_id = f"{self.session_namespace}-worker-{attempt}"
            self.worker_sessions.append(session_id)
            self.candidate_artifacts.append(copy.deepcopy(artifact))
            return artifact, {"session_id": session_id}

        if role == "reviewer":
            attempt = len(self.reviewer_sessions) + 1
            session_id = f"{self.session_namespace}-reviewer-{attempt}"
            self.reviewer_sessions.append(session_id)
            verdict = self.verdicts[attempt - 1]
            response = {
                "verdict": verdict,
                "evidence": [f"synthetic-review-evidence-{attempt}"],
                "reason_code": "requirement_mismatch" if verdict == "BLOCK" else "none",
                "feedback_ids": self.feedback_ids_by_review[attempt - 1],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = copy.deepcopy(
                    self.findings_by_review[attempt - 1]
                    if verdict == "BLOCK"
                    else []
                )
            if "prior_block_resolution" in schema.get("properties", {}):
                response["prior_block_resolution"] = _prior_block_resolution(data, response["verdict"])
            return response, {"session_id": session_id}

        raise AssertionError(f"unexpected role: {role}")


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
    )


def _repository(root: Path) -> Repository:
    _git(root, "init", "-b", "main")
    (root / "README.md").write_text("# Fixture\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(
        root,
        "-c",
        "user.name=Verification",
        "-c",
        "user.email=verification@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return Repository(root)


def _recipe() -> dict[str, Any]:
    def check(identifier: str, category: str) -> dict[str, Any]:
        return {
            "id": identifier,
            "category": category,
            "description": "Local fixture check; no network access.",
            "argv": ["python3", "-I", "-B", "-c", "pass"],
        }

    return {
        "version": 1,
        "image": _IMAGE,
        "argv": [
            "python3",
            "-I",
            "-B",
            "-m",
            "http.server",
            "8765",
            "--bind",
            "127.0.0.1",
            "--directory",
            "/workspace",
        ],
        "port": 8765,
        "health_path": "/README.md",
        "checks": [
            check("static-fixture", "static"),
            check("acceptance-fixture", "acceptance"),
            check("red-team-fixture", "red_team"),
        ],
    }


def _requirements(requirement_ids: tuple[str, ...] = ("REQ-001",)) -> dict[str, Any]:
    return {
        "summary": "Fixture requirements",
        "requirements": [
            {
                "id": identifier,
                "text": "Fixture requirement",
                "source": "issue",
                "evidence_paths": [],
            }
            for identifier in requirement_ids
        ],
        "open_questions": [],
    }


def _spec(mapped: bool = True, requirement_id: str = "REQ-001") -> dict[str, Any]:
    return {
        "summary": "Fixture specification",
        "criteria": [
            {
                "id": "AC-001",
                "requirement_id": requirement_id,
                "given": "fixture",
                "when": "fixture",
                "then": "fixture",
                "check_ids": ["acceptance-fixture" if mapped else "missing-check"],
            }
        ],
        "lean": {
            "decision": "not_applicable",
            "property": "fixture property",
            "scope": "fixture scope",
            "rationale": "Fixture only.",
        },
        "configured_acceptance_check_ids": ["acceptance-fixture"],
        "recipe_digest": workflow._canonical_digest(
            workflow.preview.normalize_recipe(_recipe())
        ),
        "acceptance_mapping_status": "evaluated",
    }


def _spec_for_requirements(requirement_ids: tuple[str, ...], *, mapped: bool = True) -> dict[str, Any]:
    spec = _spec(mapped=mapped, requirement_id=requirement_ids[0])
    spec["criteria"] = [
        {
            "id": f"AC-{index:03d}",
            "requirement_id": identifier,
            "given": f"The fixture is configured for {identifier}.",
            "when": f"The behavior in {identifier} is exercised.",
            "then": f"The observable outcome satisfies {identifier}.",
            "check_ids": ["acceptance-fixture"] if mapped else [],
        }
        for index, identifier in enumerate(requirement_ids, start=1)
    ]
    return spec


def _unconfigured_spec_for_requirements(requirement_ids: tuple[str, ...]) -> dict[str, Any]:
    spec = _spec_for_requirements(requirement_ids, mapped=False)
    spec.update(
        {
            "recipe_digest": None,
            "acceptance_mapping_status": "unevaluated",
            "configured_acceptance_check_ids": [],
        }
    )
    return spec


def _seed_review(stage: str) -> dict[str, Any]:
    return {
        "verdict": "PASS",
        "evidence": ["seed"],
        "session_id": "seed-" + stage,
        "reason_code": "none",
        "feedback_ids": [],
        "checks": [],
    }


def _seeded_artifact(
    stage: str, factory: workflow.Factory, run_id: str, revision: str,
    *, edit_content: str = "# Updated fixture\n", edit_path: str = "README.md",
) -> dict[str, Any]:
    if stage == "requirements":
        return _requirements()
    if stage == "spec":
        return _spec()
    if stage == "implement":
        edits = [{"path": edit_path, "content": edit_content}]
        state = factory.store.load(run_id)
        graph = state["stages"]["graph"]["artifact"]
        analysis = state["stages"]["analyze"]["artifact"]
        graph_digest = workflow._canonical_digest(graph)
        edit_digest = workflow._canonical_digest(edits)
        recipe_digest = state["stages"]["spec"]["artifact"]["recipe_digest"]
        change_risk = risk.assess_change_risk(
            graph,
            analysis,
            edits,
            repo=factory.repo,
            base_revision=revision,
            graph_digest=graph_digest,
            edit_digest=edit_digest,
            recipe_digest=recipe_digest,
        )
        return {
            "summary": "Fixture implementation",
            "base_revision": revision,
            "graph_digest": graph_digest,
            "edit_digest": edit_digest,
            "recipe_digest": recipe_digest,
            "change_risk": change_risk,
            "edits": edits,
            "validation": [{
                "path": edit_path,
                "mode": "100644",
                "size": len(edits[0]["content"].encode("utf-8")),
                "sha256": hashlib.sha256(edits[0]["content"].encode("utf-8")).hexdigest(),
            }],
        }
    if stage == "preview":
        state = factory.store.load(run_id)
        return {
            "branch": "factory/" + run_id,
            "revision": revision,
            "commit": revision,
            "tree": revision,
            "recipe": factory.recipe,
            "recipe_digest": factory.recipe_digest,
            "acceptance_plan_sha256": workflow.spec_acceptance_plan_digest(
                state["stages"]["spec"]["artifact"],
                state["stages"]["requirements"]["artifact"],
            ),
            "snapshot_manifest": [],
            "snapshot_digest": workflow._canonical_digest([]),
            "health": {"status": "healthy"},
            "host_proxy": {
                "status": "loopback_bind_checked",
                "observed_url": "http://127.0.0.1:8765",
            },
        }
    if stage == "verify":
        return {
            "checks": [{"id": "test:fixture", "passed": True}],
            "recipe_digest": factory.recipe_digest,
            "snapshot_digest": workflow._canonical_digest([]),
        }
    raise AssertionError("No seeded artifact for " + stage)


class SpecRepairWorkflowContractTests(unittest.TestCase):
    def setUp(self) -> None:
        skips_premise_check(self)
        self.recipe_digest = "a" * 64
        self.requirements = {"requirements": [{"id": "REQ-001", "text": "A visible result."}]}
        self.artifact = {
            "acceptance_mapping_status": "evaluated",
            "recipe_digest": self.recipe_digest,
            "configured_acceptance_check_ids": ["acceptance-fixture"],
            "criteria": [
                {
                    "id": "AC-001",
                    "requirement_id": "REQ-001",
                    "given": "A fixture is ready.",
                    "when": "The behavior runs.",
                    "then": "The visible result is produced.",
                    "check_ids": ["acceptance-fixture"],
                }
            ],
        }
        self.projection = spec_acceptance_mapping_projection(
            self.artifact, self.requirements
        )
        self.assertIsNotNone(self.projection)
        self.checks = [{"id": "acceptance_test_mapping", "passed": True}]

    def test_repair_schema_is_strict_and_requires_all_four_fields(self) -> None:
        schema = workflow._SPEC_REVIEW_SCHEMA
        agents._check_schema(schema)
        finding_schema = schema["properties"]["repair_findings"]
        self.assertEqual(finding_schema["maxItems"], workflow.MAX_SPEC_REPAIR_FINDINGS)
        self.assertEqual(finding_schema["items"]["required"], [
            "requirement_id", "criterion_id", "check_id", "gap_kind"
        ])
        self.assertEqual(
            finding_schema["items"]["properties"]["gap_kind"]["enum"],
            list(SPEC_REPAIR_GAP_KINDS),
        )

    def test_repair_schema_is_enabled_only_for_current_mapped_spec_with_all_checks_passed(self) -> None:
        self.assertIsNotNone(
            workflow._spec_repair_projection_for_review(
                "spec", self.artifact, self.requirements, self.recipe_digest, self.checks
            )
        )
        rejected = (
            workflow._spec_repair_projection_for_review(
                "requirements", self.artifact, self.requirements, self.recipe_digest, self.checks
            ),
            workflow._spec_repair_projection_for_review(
                "spec", self.artifact, self.requirements, None, self.checks
            ),
            workflow._spec_repair_projection_for_review(
                "spec", self.artifact, self.requirements, "b" * 64, self.checks
            ),
            workflow._spec_repair_projection_for_review(
                "spec",
                self.artifact,
                self.requirements,
                self.recipe_digest,
                [{"id": "coverage:REQ-001", "passed": False}],
            ),
        )
        self.assertEqual(rejected, (None, None, None, None))

    def test_only_a_whole_mapping_consistent_finding_set_is_kept(self) -> None:
        valid = [
            {
                "requirement_id": "REQ-001",
                "criterion_id": None,
                "check_id": None,
                "gap_kind": "missing_scenario",
            },
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": None,
                "gap_kind": "outcome_mismatch",
            },
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_id": "acceptance-fixture",
                "gap_kind": "check_observation_mismatch",
            },
        ]
        response = {
            "verdict": "BLOCK",
            "reason_code": "requirement_mismatch",
            "feedback_ids": [],
            "repair_findings": valid,
        }
        self.assertEqual(
            workflow._validated_spec_repair_findings(response, self.projection), valid
        )

        invalid = [
            *valid[:1],
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-999",
                "check_id": None,
                "gap_kind": "outcome_mismatch",
            },
        ]
        response["repair_findings"] = invalid
        self.assertIsNone(
            workflow._validated_spec_repair_findings(response, self.projection)
        )
        self.assertEqual(response["verdict"], "BLOCK")
        self.assertEqual(response["feedback_ids"], [])

    def test_requirement_link_mismatch_uses_the_same_requirement_criterion_row(self) -> None:
        requirements = {
            "requirements": [
                {"id": "REQ-001", "text": "First approved behavior."},
                {"id": "REQ-002", "text": "Second approved behavior."},
            ]
        }
        artifact = {
            **self.artifact,
            "criteria": [
                {"id": "AC-001", "requirement_id": "REQ-001", "check_ids": ["acceptance-fixture"]},
                {"id": "AC-002", "requirement_id": "REQ-002", "check_ids": ["acceptance-fixture"]},
            ],
        }
        projection = spec_acceptance_mapping_projection(artifact, requirements)
        valid = {
            "requirement_id": "REQ-001",
            "criterion_id": "AC-001",
            "check_id": None,
            "gap_kind": "requirement_link_mismatch",
        }
        self.assertEqual(
            workflow._validated_spec_repair_findings(
                {"verdict": "BLOCK", "reason_code": "requirement_mismatch", "repair_findings": [valid]},
                projection,
            ),
            [valid],
        )
        self.assertIsNone(
            workflow._validated_spec_repair_findings(
                {
                    "verdict": "BLOCK",
                    "reason_code": "requirement_mismatch",
                    "repair_findings": [{**valid, "requirement_id": "REQ-002"}],
                },
                projection,
            )
        )

        mapping = {
            "status": "proposed",
            "approval": "not_approved",
            "mapping_status": "evaluated",
            "plan_status": "bound",
            "attempt": 1,
            "artifact_sha256": "b" * 64,
            "recipe_digest": self.recipe_digest,
            "plan_sha256": "c" * 64,
            "projection_sha256": "d" * 64,
            "requirements": [
                {"requirement_id": "REQ-001", "criterion_id": "AC-001", "check_ids": ["acceptance-fixture"]},
                {"requirement_id": "REQ-002", "criterion_id": "AC-002", "check_ids": ["acceptance-fixture"]},
            ],
        }
        repair = {
            "attempt": 1,
            "artifact_sha256": "b" * 64,
            "recipe_digest": self.recipe_digest,
            "plan_sha256": "c" * 64,
            "projection_sha256": "d" * 64,
            "findings": [{**valid, "mapped_check_ids": ["acceptance-fixture"]}],
        }
        self.assertTrue(cli._spec_repair_matches_acceptance_mapping(repair, mapping))
        action = cli._spec_repair_next_action(repair, exhausted=False)
        self.assertIn("derive a new criterion from the named approved requirement", action)
        self.assertIn("Do not guess a different requirement", action)
        self.assertNotIn("prior criterion", action)
        full_repair = {
            **repair,
            "findings": [repair["findings"][0]] * workflow.MAX_SPEC_REPAIR_FINDINGS,
        }
        full_action = cli._spec_repair_next_action(full_repair, exhausted=False)
        self.assertIsNotNone(full_action)
        self.assertLessEqual(len(full_action), 8_192)
        wrong_pair = {
            **repair,
            "findings": [
                {**repair["findings"][0], "criterion_id": "AC-002"}
            ],
        }
        self.assertFalse(cli._spec_repair_matches_acceptance_mapping(wrong_pair, mapping))

    def test_pass_with_findings_is_rejected_and_other_block_reason_drops_findings(self) -> None:
        finding = {
            "requirement_id": "REQ-001",
            "criterion_id": "AC-001",
            "check_id": None,
            "gap_kind": "trigger_mismatch",
        }
        with self.assertRaises(AgentResponseContractError):
            workflow._validated_spec_repair_findings(
                {"verdict": "PASS", "repair_findings": [finding]}, self.projection
            )
        self.assertIsNone(
            workflow._validated_spec_repair_findings(
                {
                    "verdict": "BLOCK",
                    "reason_code": "other",
                    "repair_findings": [finding],
                },
                self.projection,
            )
        )

    def test_structured_only_retry_anchors_use_exact_registry_entries_and_existing_limit(self) -> None:
        findings = [
            {
                "requirement_id": f"REQ-{index:03d}",
                "criterion_id": f"AC-{index:03d}",
                "check_id": None,
                "gap_kind": "outcome_mismatch",
            }
            for index in range(1, 13)
        ]
        registry = [
            {"id": finding["criterion_id"], "provenance": "candidate_acceptance"}
            for finding in findings
        ]
        anchors = workflow._spec_repair_feedback_anchors(findings, registry)
        self.assertEqual(anchors, [f"AC-{index:03d}" for index in range(1, 11)])
        self.assertIsNone(
            workflow._spec_repair_feedback_anchors(
                findings,
                [
                    {"id": finding["criterion_id"], "provenance": "approved_acceptance"}
                    for finding in findings
                ],
            )
        )

    def test_retry_context_requires_exact_block_history_and_the_current_recipe(self) -> None:
        context = {
            "attempt": 2,
            "artifact_sha256": "b" * 64,
            "review_sha256": "c" * 64,
            "recipe_digest": self.recipe_digest,
            "plan_sha256": "d" * 64,
            "projection_sha256": "e" * 64,
            "findings": [],
        }
        state = {
            "stages": {
                "spec": {
                    "history": [
                        {
                            "attempt": 2,
                            "status": "blocked",
                            "review_sha256": context["review_sha256"],
                        }
                    ]
                }
            }
        }
        prior = {"attempt": 2, "review_sha256": context["review_sha256"]}
        with patch.object(workflow, "spec_repair_context", return_value=context):
            self.assertEqual(
                workflow.Factory._verified_spec_repair_for_retry(
                    state, prior, self.recipe_digest
                ),
                context,
            )
            self.assertIsNone(
                workflow.Factory._verified_spec_repair_for_retry(
                    state, {**prior, "review_sha256": "f" * 64}, self.recipe_digest
                )
            )
            self.assertIsNone(
                workflow.Factory._verified_spec_repair_for_retry(
                    state, prior, "0" * 64
                )
            )

    def test_later_failed_attempt_cannot_reuse_findings_from_invalid_prior_block(self) -> None:
        review_sha256 = "c" * 64
        source_block = {
            "attempt": 1,
            "status": "blocked",
            "reviewer_verdict": "PASS",
            "checks_verdict": "PASS",
            "stop_source": "reviewer_only",
            "reason_code": "requirement_mismatch",
            "failed_check_ids": [],
            "review_sha256": review_sha256,
            "spec_repair_findings": [{"requirement_id": "REQ-001"}],
            "spec_repair_binding": {},
        }
        failed_retry = {
            "attempt": 2,
            "status": "failed",
            "prior_block": {"attempt": 1, "review_sha256": review_sha256},
        }
        state = {"stages": {"spec": {"history": [source_block, failed_retry]}}}
        with self.assertRaisesRegex(StateError, "source attempt is invalid"):
            workflow.Factory._verified_spec_repair_for_retry(
                state, failed_retry["prior_block"], self.recipe_digest
            )

    def test_spec_history_status_adds_only_verified_repair_context(self) -> None:
        context = {
            "attempt": 1,
            "artifact_sha256": "b" * 64,
            "review_sha256": "c" * 64,
            "recipe_digest": self.recipe_digest,
            "plan_sha256": "d" * 64,
            "projection_sha256": "e" * 64,
            "findings": [],
        }
        entry = {"attempt": 1, "status": "blocked"}
        with patch.object(workflow, "spec_repair_context", return_value=context):
            self.assertEqual(
                workflow._status_attempt("spec", entry)["spec_repair"], context
            )


class ReviewReasonContractTests(unittest.TestCase):
    def setUp(self) -> None:
        skips_premise_check(self)

    def _factory(self, repo: Repository, verdict: str, reason_code: str):
        agent = FixedReviewAgent(verdict, reason_code)
        return workflow.Factory(repo, agent, _recipe()), agent

    def _seed_passed(self, factory: workflow.Factory, run_id: str, stage: str, artifact: dict[str, Any]) -> None:
        factory.store.run_stage(
            run_id,
            stage,
            lambda _state, value=artifact: value,
            lambda _artifact, _state, current=stage: _seed_review(current),
        )

    def _seed_before(
        self,
        factory: workflow.Factory,
        run_id: str,
        stage: str,
        requirement_seed: dict[str, Any] | None = None,
    ) -> None:
        if STAGES.index(stage) >= STAGES.index("requirements"):
            factory.store.bind_issue(run_id, _ISSUE)
        revision = factory.repo.revision
        for prior in STAGES[: STAGES.index(stage)]:
            state = factory.store.load(run_id)
            if prior in {"analyze", "graph"}:
                artifact = factory._produce(run_id, prior, state)
            elif prior == "requirements" and requirement_seed is not None:
                artifact = requirement_seed
            else:
                artifact = _seeded_artifact(prior, factory, run_id, revision)
            self._seed_passed(factory, run_id, prior, artifact)
        if STAGES.index(stage) >= STAGES.index("requirements"):
            self._record_synthetic_issue_adopt(factory, run_id)

    def _record_synthetic_issue_adopt(
        self, factory: workflow.Factory, run_id: str
    ) -> None:
        original_agents = factory.agents
        factory.agents = IssueAdoptionFixtureAgent()
        try:
            result = factory.triage_issue_intake(run_id)
        finally:
            factory.agents = original_agents
        self.assertEqual(result["decision"], "adopt")
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["review_verdict"], "PASS")
        self.assertTrue(result["review_match"])
        self.assertNotEqual(result["worker_session_id"], result["reviewer_session_id"])

    def _run_blocked(
        self,
        factory: workflow.Factory,
        agent: FixedReviewAgent,
        run_id: str,
        stage: str,
        artifact: dict[str, Any],
        *,
        retry_reason: str | None = None,
    ):
        if stage == "preview" and "acceptance_plan_sha256" not in artifact:
            state = factory.store.load(run_id)
            artifact = {
                **artifact,
                "acceptance_plan_sha256": workflow.spec_acceptance_plan_digest(
                    state["stages"]["spec"]["artifact"],
                    state["stages"]["requirements"]["artifact"],
                ),
            }
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.store.run_stage(
                run_id,
                stage,
                lambda _state: artifact,
                lambda item, state: factory._review(stage, item, state, run_id),
                retry_reason=retry_reason,
            )
        persisted = factory.store.load(run_id)
        internal = factory.status(run_id)["stages"][stage]
        public = cli._safe_status(factory.status(run_id))["stages"][stage]
        self.assertEqual(persisted["stages"][stage]["status"], "blocked")
        self.assertEqual(internal["status"], "blocked")
        self.assertEqual(public["status"], "blocked")
        self.assertEqual(persisted["reviews"][stage]["verdict"], "BLOCK")
        self.assertEqual(public["review"]["verdict"], "BLOCK")
        self.assertEqual(agent.calls, [(stage, "reviewer")])
        return persisted, internal, public

    def _cli_status(self, factory: workflow.Factory, run_id: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["status", "--repo", str(factory.repo.root), "--run", run_id],
                factory_factory=lambda *_args: factory,
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def _cli_stage(
        self,
        factory: workflow.Factory,
        run_id: str,
        stage: str,
        *,
        retry_reason: str | None = None,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        args = [
            "stage",
            stage,
            "--repo",
            str(factory.repo.root),
            "--run",
            run_id,
            "--allow-model-data",
        ]
        if retry_reason is not None:
            args.extend(["--retry-reason", retry_reason])
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(args, factory_factory=lambda *_args: factory)
        return code, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def _structured_spec_repair_fixture() -> tuple[
        dict[str, Any], dict[str, Any], list[list[dict[str, Any]]], list[list[str]]
    ]:
        requirement_ids = tuple(f"REQ-{index:03d}" for index in range(1, 10))
        configured_check_ids = [
            *[f"acceptance-{index:03d}" for index in range(1, 8)],
            "legacy-save-reset",
        ]
        recipe = _recipe()
        recipe["checks"] = [
            item for item in recipe["checks"] if item["category"] != "acceptance"
        ] + [
            {
                "id": identifier,
                "category": "acceptance",
                "description": "Synthetic public acceptance contract.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
            }
            for identifier in configured_check_ids
        ]
        requirements = _requirements(requirement_ids)
        for item in requirements["requirements"]:
            item["text"] = (
                f"The synthetic application persists the selected result for {item['id']}."
            )
        findings_by_review = [
            [
                {
                    "requirement_id": "REQ-002",
                    "criterion_id": "AC-002",
                    "check_id": "legacy-save-reset",
                    "gap_kind": "check_observation_mismatch",
                }
            ],
            [
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-003",
                    "check_id": None,
                    "gap_kind": "outcome_mismatch",
                },
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-001",
                    "check_id": None,
                    "gap_kind": "precondition_mismatch",
                },
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-002",
                    "check_id": None,
                    "gap_kind": "trigger_mismatch",
                },
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-002",
                    "check_id": None,
                    "gap_kind": "requirement_link_mismatch",
                },
                {
                    "requirement_id": "REQ-003",
                    "criterion_id": "AC-006",
                    "check_id": None,
                    "gap_kind": "outcome_mismatch",
                },
                {
                    "requirement_id": "REQ-003",
                    "criterion_id": "AC-007",
                    "check_id": None,
                    "gap_kind": "precondition_mismatch",
                },
                {
                    "requirement_id": "REQ-004",
                    "criterion_id": "AC-008",
                    "check_id": "legacy-save-reset",
                    "gap_kind": "check_observation_mismatch",
                },
            ],
            [
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-001",
                    "check_id": None,
                    "gap_kind": "outcome_mismatch",
                },
                {
                    "requirement_id": "REQ-004",
                    "criterion_id": "AC-004",
                    "check_id": None,
                    "gap_kind": "trigger_mismatch",
                },
            ],
        ]
        feedback_ids_by_review = [
            ["AC-002", "REQ-002", "legacy-save-reset"],
            [
                "REQ-001",
                "AC-003",
                "AC-001",
                "AC-002",
                "REQ-003",
                "AC-006",
                "AC-007",
                "REQ-004",
                "AC-008",
            ],
            ["AC-001", "AC-004", "REQ-004"],
        ]
        return recipe, requirements, findings_by_review, feedback_ids_by_review

    def _seed_spec_run(
        self, factory: workflow.Factory, run_id: str, requirements: dict[str, Any]
    ) -> None:
        self._seed_before(factory, run_id, "spec", requirements)

    def test_wrong_stage_reviewer_reasons_remain_blocked_and_are_classified(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            analyze_factory, analyze_agent = self._factory(repo, "BLOCK", "report_mismatch")
            analyze_run = analyze_factory.new_run()
            analyze_artifact = analyze_factory._produce(
                analyze_run, "analyze", analyze_factory.store.load(analyze_run)
            )
            analyze_state, analyze_status, analyze_public = self._run_blocked(
                analyze_factory,
                analyze_agent,
                analyze_run,
                "analyze",
                analyze_artifact,
            )
            self.assertEqual(
                analyze_state["reviews"]["analyze"]["reason_code"],
                workflow.OUT_OF_STAGE_REVIEW_REASON,
            )
            self.assertEqual(analyze_status["review"]["reason_code"], workflow.OUT_OF_STAGE_REVIEW_REASON)
            self.assertEqual(analyze_public["review"]["reason_code"], workflow.OUT_OF_STAGE_REVIEW_REASON)
            self.assertTrue(all(item["passed"] is True for item in analyze_state["checks"]["analyze"]))
            analyze_prompt = analyze_agent.instructions["analyze"]
            self.assertIn("insufficient_context:", analyze_prompt)
            self.assertIn("other:", analyze_prompt)
            self.assertNotIn("report_mismatch:", analyze_prompt)
            self.assertIn("response schema intentionally accepts all known global", analyze_prompt)
            self.assertIn("stage_inapplicable", analyze_prompt)
            self.assertIn(
                "report_mismatch",
                analyze_agent.schemas["analyze"]["properties"]["reason_code"]["enum"],
            )

            requirements_factory, requirements_agent = self._factory(
                repo, "BLOCK", "missing_acceptance_mapping"
            )
            requirements_run = requirements_factory.new_run()
            self._seed_before(requirements_factory, requirements_run, "requirements")
            requirements_state, requirements_status, requirements_public = self._run_blocked(
                requirements_factory,
                requirements_agent,
                requirements_run,
                "requirements",
                _requirements(),
            )
            self.assertEqual(
                requirements_state["reviews"]["requirements"]["reason_code"],
                workflow.OUT_OF_STAGE_REVIEW_REASON,
            )
            self.assertEqual(
                requirements_status["review"]["reason_code"],
                workflow.OUT_OF_STAGE_REVIEW_REASON,
            )
            self.assertEqual(
                requirements_public["review"]["reason_code"],
                workflow.OUT_OF_STAGE_REVIEW_REASON,
            )
            self.assertTrue(
                all(item["passed"] is True for item in requirements_state["checks"]["requirements"])
            )
            requirements_prompt = requirements_agent.instructions["requirements"]
            self.assertIn("requirement_mismatch:", requirements_prompt)
            self.assertNotIn("missing_acceptance_mapping:", requirements_prompt)

    def test_reviewer_and_deterministic_blocks_keep_separate_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            reviewer_factory, reviewer_agent = self._factory(
                repo, "BLOCK", "missing_acceptance_mapping"
            )
            reviewer_run = reviewer_factory.new_run()
            self._seed_before(reviewer_factory, reviewer_run, "spec")
            reviewer_state, _reviewer_status, _reviewer_public = self._run_blocked(
                reviewer_factory,
                reviewer_agent,
                reviewer_run,
                "spec",
                _spec(mapped=True),
            )
            self.assertTrue(all(item["passed"] is True for item in reviewer_state["checks"]["spec"]))
            self.assertEqual(
                reviewer_state["reviews"]["spec"]["reason_code"], "missing_acceptance_mapping"
            )
            blocked_entry = reviewer_state["stages"]["spec"]["history"][-1]
            self.assertNotIn("artifact", reviewer_state["stages"]["spec"])
            self.assertIn("spec_mapping_projection", blocked_entry)
            self.assertEqual(
                set(blocked_entry["spec_mapping_projection"]),
                {
                    "schema_version",
                    "approval",
                    "attempt",
                    "artifact_sha256",
                    "projection_sha256",
                    "mapping_status",
                    "plan_status",
                    "recipe_digest",
                    "plan_sha256",
                    "acceptance_check_ids",
                    "requirements",
                    "unmapped_requirement_ids",
                    "unmapped_criterion_ids",
                },
            )
            code, stdout, stderr = self._cli_status(reviewer_factory, reviewer_run)
            self.assertEqual(code, 0, stderr)
            cli_status = json.loads(stdout)["status"]
            mapping = cli_status["acceptance_mapping"]
            self.assertEqual(mapping["status"], "proposed")
            self.assertEqual(mapping["approval"], "not_approved")
            self.assertEqual(mapping["mapping_status"], "evaluated")
            self.assertEqual(
                mapping["requirements"],
                [
                    {
                        "requirement_id": "REQ-001",
                        "criterion_id": "AC-001",
                        "check_ids": ["acceptance-fixture"],
                    }
                ],
            )
            self.assertEqual(cli_status["stop_gate"]["reason"], "spec_review_blocked")
            self.assertIn("next_action", cli_status["stop_gate"])
            self.assertNotIn("Fixture specification", stdout)
            self.assertNotIn("Given", stdout)

            deterministic_factory, deterministic_agent = self._factory(repo, "PASS", "none")
            deterministic_run = deterministic_factory.new_run()
            self._seed_before(deterministic_factory, deterministic_run, "spec")
            deterministic_state, _deterministic_status, _deterministic_public = self._run_blocked(
                deterministic_factory,
                deterministic_agent,
                deterministic_run,
                "spec",
                _spec(mapped=False),
            )
            failed = [
                item["id"]
                for item in deterministic_state["checks"]["spec"]
                if item["passed"] is False
            ]
            self.assertEqual(failed, ["acceptance_test_mapping"])
            self.assertEqual(
                deterministic_state["reviews"]["spec"]["reason_code"],
                "missing_acceptance_mapping",
            )
            code, stdout, stderr = self._cli_status(deterministic_factory, deterministic_run)
            self.assertEqual(code, 0, stderr)
            mapping = json.loads(stdout)["status"]["acceptance_mapping"]
            self.assertEqual(mapping["status"], "unavailable")
            self.assertEqual(mapping["approval"], "not_approved")
            self.assertEqual(mapping["reason"], "blocked_spec_mapping_unavailable")

    def test_spec_status_diagnostics_include_requirement_gaps_beyond_ten_ids(self) -> None:
        requirement_ids = tuple(f"REQ-{index:03d}" for index in range(1, 13))
        for recipe_configured in (True, False):
            with self.subTest(recipe_configured=recipe_configured), tempfile.TemporaryDirectory() as td:
                repo = _repository(Path(td))
                agent = FixedReviewAgent("BLOCK", "requirement_mismatch", ["REQ-012"])
                factory = workflow.Factory(repo, agent, _recipe() if recipe_configured else None)
                run_id = factory.new_run()
                self._seed_before(factory, run_id, "spec", _requirements(requirement_ids))
                candidate = (
                    _spec(mapped=True)
                    if recipe_configured
                    else _unconfigured_spec_for_requirements(("REQ-001",))
                )
                state, _stage_status, _public = self._run_blocked(
                    factory, agent, run_id, "spec", candidate
                )
                status = factory.status(run_id)

                self.assertEqual(
                    status.get("spec_diagnostics"),
                    {
                        "missing_requirement_ids": list(requirement_ids[1:]),
                        "acceptance_test_mapping": "passed",
                    },
                )
                latest = state["stages"]["spec"]["history"][-1]
                self.assertEqual(
                    latest["failed_check_ids"],
                    [f"coverage:{identifier}" for identifier in requirement_ids[1:11]],
                )
                self.assertEqual(len(latest["failed_check_ids"]), 10)
                code, stdout, stderr = self._cli_status(factory, run_id)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(
                    json.loads(stdout)["status"]["spec_diagnostics"],
                    status["spec_diagnostics"],
                )

    def test_spec_status_diagnostics_do_not_infer_gaps_from_reviewer_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = FixedReviewAgent("BLOCK", "requirement_mismatch", ["REQ-001"])
            factory = workflow.Factory(repo, agent, _recipe())
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec")
            _state, _stage_status, _public = self._run_blocked(
                factory, agent, run_id, "spec", _spec(mapped=True)
            )
            status = factory.status(run_id)

            self.assertEqual(
                status.get("spec_diagnostics"),
                {"missing_requirement_ids": [], "acceptance_test_mapping": "passed"},
            )

    def test_spec_status_diagnostics_report_mapping_and_coverage_failures_separately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            recipe_without_acceptance = _recipe()
            recipe_without_acceptance["checks"] = [
                item
                for item in recipe_without_acceptance["checks"]
                if item["category"] != "acceptance"
            ]
            agent = FixedReviewAgent("PASS", "none")
            factory = workflow.Factory(repo, agent, recipe_without_acceptance)
            run_id = factory.new_run()
            self._seed_before(
                factory, run_id, "spec", _requirements(("REQ-001", "REQ-002"))
            )
            candidate = _spec_for_requirements(("REQ-001",), mapped=False)
            candidate["recipe_digest"] = factory.recipe_digest
            candidate["configured_acceptance_check_ids"] = []
            _state, _stage_status, _public = self._run_blocked(
                factory, agent, run_id, "spec", candidate
            )

            self.assertEqual(
                factory.status(run_id)["spec_diagnostics"],
                {
                    "missing_requirement_ids": ["REQ-002"],
                    "acceptance_test_mapping": "failed",
                },
            )

    def test_verified_spec_diagnostics_fail_closed_on_stale_or_inconsistent_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = FixedReviewAgent("PASS", "none")
            factory = workflow.Factory(repo, agent, _recipe())
            run_id = factory.new_run()
            requirement_ids = ("REQ-001", "REQ-002", "REQ-003")
            self._seed_before(factory, run_id, "spec", _requirements(requirement_ids))
            _state, _status, _public = self._run_blocked(
                factory,
                agent,
                run_id,
                "spec",
                _spec_for_requirements(("REQ-001",), mapped=True),
            )
            persisted = factory.store.load(run_id)
            expected = {
                "missing_requirement_ids": ["REQ-002", "REQ-003"],
                "acceptance_test_mapping": "passed",
            }
            self.assertEqual(workflow.Factory._verified_spec_diagnostics(persisted), expected)

            stale_attempt = copy.deepcopy(persisted)
            stale_attempt["stages"]["spec"]["history"][-1]["attempt"] = 2
            inconsistent_digest = copy.deepcopy(persisted)
            inconsistent_digest["stages"]["spec"]["history"][-1]["review_sha256"] = "f" * 64
            split_checks = copy.deepcopy(persisted)
            split_checks["reviews"]["spec"]["checks"][0]["passed"] = False
            wrong_history_ids = copy.deepcopy(persisted)
            wrong_history_ids["stages"]["spec"]["history"][-1]["failed_check_ids"] = [
                "coverage:REQ-003"
            ]
            unknown_requirement = copy.deepcopy(persisted)
            for checks in (
                unknown_requirement["checks"]["spec"],
                unknown_requirement["reviews"]["spec"]["checks"],
            ):
                for item in checks:
                    if item["id"] == "coverage:REQ-002":
                        item["id"] = "coverage:REQ-999"
            latest = unknown_requirement["stages"]["spec"]["history"][-1]
            latest["emitted_check_ids"] = [item["id"] for item in unknown_requirement["checks"]["spec"]]
            latest["failed_check_ids"] = [
                item["id"]
                for item in unknown_requirement["checks"]["spec"]
                if item["passed"] is False
            ][:10]
            latest["review_sha256"] = workflow._canonical_digest(
                unknown_requirement["reviews"]["spec"]
            )

            for invalid in (
                stale_attempt,
                inconsistent_digest,
                split_checks,
                wrong_history_ids,
                unknown_requirement,
            ):
                with self.subTest(invalid=invalid):
                    self.assertIsNone(workflow.Factory._verified_spec_diagnostics(invalid))

    def test_spec_retry_uses_verified_missing_ids_and_independent_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            requirement_ids = tuple(f"REQ-{index:03d}" for index in range(1, 10))
            requirements = _requirements(requirement_ids)
            for item in requirements["requirements"]:
                item["text"] = f"The application persists the selected result for {item['id']}."
            first_agent = FixedReviewAgent(
                "BLOCK", "requirement_mismatch", ["REQ-007", "REQ-008", "REQ-009"]
            )
            first_agent.sequence = 100
            factory = workflow.Factory(repo, first_agent, None)
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec", requirements)
            _first_state, _first_stage_status, _first_public = self._run_blocked(
                factory,
                first_agent,
                run_id,
                "spec",
                _unconfigured_spec_for_requirements(requirement_ids[:7]),
            )
            first_status = factory.status(run_id)
            self.assertEqual(
                first_status["spec_diagnostics"],
                {
                    "missing_requirement_ids": ["REQ-008", "REQ-009"],
                    "acceptance_test_mapping": "passed",
                },
            )
            self.assertNotIn("REQ-007", first_status["spec_diagnostics"]["missing_requirement_ids"])
            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(
                json.loads(stdout)["status"]["spec_diagnostics"],
                first_status["spec_diagnostics"],
            )

            second_agent = FixedReviewAgent(
                "BLOCK", "requirement_mismatch", ["REQ-007", "REQ-008", "REQ-009"]
            )
            second_agent.sequence = 200
            factory.agents = second_agent
            _second_state, _second_stage_status, _second_public = self._run_blocked(
                factory,
                second_agent,
                run_id,
                "spec",
                _unconfigured_spec_for_requirements(requirement_ids[:6]),
                retry_reason="review_feedback_applied",
            )
            second_status = factory.status(run_id)
            self.assertEqual(
                second_status["spec_diagnostics"],
                {
                    "missing_requirement_ids": ["REQ-007", "REQ-008", "REQ-009"],
                    "acceptance_test_mapping": "passed",
                },
            )
            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(
                json.loads(stdout)["status"]["spec_diagnostics"],
                second_status["spec_diagnostics"],
            )

            before = factory.store.load(run_id)
            prior_approvals = copy.deepcopy(before.get("operator_approvals", {}))
            repair_agent = SpecRepairAgent()
            factory.agents = repair_agent
            code, stdout, stderr = self._cli_stage(
                factory,
                run_id,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(json.loads(stdout)["result"]["status"], "passed")
            repaired = factory.store.load(run_id)

            self.assertEqual(
                repair_agent.inputs[0]["retry_missing_requirement_ids"],
                ["REQ-007", "REQ-008", "REQ-009"],
            )
            self.assertEqual(
                [item["requirement_id"] for item in repair_agent.inputs[0]["coverage_checklist"]],
                list(requirement_ids),
            )
            self.assertEqual(
                repair_agent.inputs[0]["acceptance_criteria_budget"]["candidate_maximum"], 40
            )
            self.assertIn("retry_missing_requirement_ids", repair_agent.instructions[0])
            self.assertEqual(repair_agent.schemas[0]["properties"]["criteria"]["maxItems"], 40)
            self.assertIn("every approved requirement", repair_agent.instructions[-1])
            self.assertEqual(repaired["reviews"]["spec"]["verdict"], "PASS")
            self.assertNotEqual(
                repaired["reviews"]["spec"]["session_id"],
                repaired["stages"]["spec"]["artifact"]["agent"]["session_id"],
            )
            self.assertEqual(
                [item["requirement_id"] for item in repaired["stages"]["spec"]["artifact"]["criteria"]],
                list(requirement_ids),
            )
            self.assertTrue(
                all(item["passed"] is True for item in repaired["checks"]["spec"])
            )
            self.assertEqual(repaired.get("operator_approvals", {}), prior_approvals)
            self.assertNotIn("spec_diagnostics", factory.status(run_id))
            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            final_status = json.loads(stdout)["status"]
            self.assertNotIn("spec_diagnostics", final_status)
            self.assertEqual(final_status["stop_gate"]["stage"], "implement")
            self.assertEqual(final_status["stages"]["implement"]["status"], "pending")
            self.assertEqual(final_status["stages"]["preview"]["status"], "pending")

    def test_implement_block_diagnostic_uses_current_approved_rows_and_exhausts_budget(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            factory, _ = self._factory(repo, "BLOCK", "requirement_mismatch")
            run_id = factory.new_run()
            ids = ("REQ-001", "REQ-007")
            self._seed_before(factory, run_id, "spec", _requirements(ids))
            self._seed_passed(factory, run_id, "spec", _spec_for_requirements(ids))
            first = {"criterion_id": "AC-001", "requirement_id": ids[0], "position": 1}
            second = {"criterion_id": "AC-002", "requirement_id": ids[1], "position": 2}
            for attempt, targets in enumerate(([first], [second, first], [second]), 1):
                feedback = [item["criterion_id"] for item in targets]
                agent = FixedReviewAgent("BLOCK", "requirement_mismatch", feedback)
                agent.sequence = attempt * 10
                factory.agents = agent
                candidate = _seeded_artifact(
                    "implement", factory, run_id, repo.revision, edit_content=f"EDIT_CANARY_161_{attempt}\n",
                )
                candidate["agent"] = {"session_id": f"synthetic-worker-{attempt}"}
                if attempt == 2:
                    candidate["base_revision"] = "0" * 40  # Also fail the deterministic edit check.
                state, internal, public = self._run_blocked(
                    factory, agent, run_id, "implement", candidate,
                    retry_reason="review_feedback_applied" if attempt > 1 else None,
                )
                self.assertNotEqual(state["reviews"]["implement"]["session_id"], candidate["agent"]["session_id"])
                self.assertNotIn("artifact", state["stages"]["implement"])
                expected = {
                    "kind": "requirement_mismatch", "attempt": attempt, "targets": targets,
                    "source": "both" if attempt == 2 else "reviewer_only",
                    "failed_checks": ["reviewed_proposed_edits"] if attempt == 2 else [],
                }
                for stage in (internal, public):
                    self.assertEqual(stage["diagnostic"], expected)
                    self.assertEqual(stage["attempts"], attempt)
                    self.assertNotIn("EDIT_CANARY_161", json.dumps(stage))
                    self.assertTrue(all("diagnostic" not in entry for entry in stage["history"]))
                self.assertNotIn("EDIT_CANARY_161", json.dumps(state))
                if attempt == 1:
                    forged = factory.status(run_id)
                    forged["stages"]["implement"]["diagnostic"]["targets"][0]["position"] = True
                    self.assertNotIn("diagnostic", cli._safe_status(forged)["stages"]["implement"])

            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(json.loads(stdout)["status"]["stages"]["implement"]["diagnostic"], expected)
            self.assertNotIn("EDIT_CANARY_161", stdout + stderr)
            with self.assertRaisesRegex(StateError, "exhausted its 3-attempt budget"):
                factory.store.run_stage(
                    run_id, "implement", lambda _: self.fail("fourth worker"),
                    lambda *_: self.fail("fourth review"), retry_reason="review_feedback_applied",
                )
            self.assertEqual(factory.store.load(run_id), state)

            stale = copy.deepcopy(state)
            stale["stages"]["implement"]["history"][-1]["review_sha256"] = "0" * 64
            with patch.object(factory.store, "load_status", return_value=stale):
                self.assertNotIn("diagnostic", factory.status(run_id)["stages"]["implement"])
            for key, value in (("attempt", 1), ("targets", [first]), ("body", "UNTRUSTED_161")):
                forged = factory.status(run_id)
                forged["stages"]["implement"]["diagnostic"][key] = value
                safe = cli._safe_status(forged)
                self.assertNotIn("diagnostic", safe["stages"]["implement"])
                self.assertNotIn("UNTRUSTED_161", json.dumps(safe))

    def test_implement_block_without_current_criterion_keeps_block_without_diagnostic(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            for ids, path in (([], "README.md"), (["AC-999"], "README.md"), (["README.md"], "README.md"),
                              (["AC-001"], "AC-001")):  # Both candidate_edit and approved_acceptance.
                with self.subTest(ids=ids, path=path):
                    factory, agent = self._factory(repo, "BLOCK", "requirement_mismatch")
                    agent.feedback_ids = ids
                    run_id = factory.new_run()
                    self._seed_before(factory, run_id, "implement")
                    _, internal, public = self._run_blocked(
                        factory, agent, run_id, "implement",
                        _seeded_artifact("implement", factory, run_id, repo.revision, edit_path=path),
                    )
                    for stage in (internal, public):
                        self.assertNotIn("diagnostic", stage)

    def test_three_spec_blocks_show_latest_gaps_and_exhaust_same_run_before_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            requirement_ids = tuple(f"REQ-{index:03d}" for index in range(1, 10))
            requirements = _requirements(requirement_ids)
            factory = workflow.Factory(
                repo,
                FixedReviewAgent("BLOCK", "requirement_mismatch"),
                None,
            )
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec", requirements)

            attempts = (
                (100, requirement_ids[:7], ["REQ-008", "REQ-009"]),
                (200, requirement_ids[:6], ["REQ-007", "REQ-008", "REQ-009"]),
                (300, requirement_ids[:7], ["REQ-008", "REQ-009"]),
            )
            reviewer_sessions: list[str] = []
            for number, (session_start, covered_ids, missing_ids) in enumerate(attempts, start=1):
                agent = FixedReviewAgent(
                    "BLOCK", "requirement_mismatch", ["REQ-007", "REQ-008", "REQ-009"]
                )
                agent.sequence = session_start
                factory.agents = agent
                candidate = _unconfigured_spec_for_requirements(covered_ids)
                candidate["summary"] = f"Distinct synthetic candidate {number}."
                if number > 1:
                    self._run_blocked(
                        factory,
                        agent,
                        run_id,
                        "spec",
                        candidate,
                        retry_reason="review_feedback_applied",
                    )
                else:
                    self._run_blocked(factory, agent, run_id, "spec", candidate)

                saved = factory.store.load(run_id)
                review = saved["reviews"]["spec"]
                latest = saved["stages"]["spec"]["history"][-1]
                reviewer_sessions.append(review["session_id"])
                self.assertEqual(review["reviewer_feedback_ids"], ["REQ-007", "REQ-008", "REQ-009"])
                self.assertEqual(latest["attempt"], number)
                self.assertEqual(latest["status"], "blocked")
                self.assertEqual(latest["reviewer_verdict"], "BLOCK")
                status = factory.status(run_id)
                self.assertEqual(
                    status["spec_diagnostics"],
                    {
                        "missing_requirement_ids": missing_ids,
                        "acceptance_test_mapping": "passed",
                    },
                )
            self.assertEqual(len(set(reviewer_sessions)), 3)

            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            cli_status = json.loads(stdout)["status"]
            self.assertEqual(cli_status["spec_diagnostics"], status["spec_diagnostics"])
            self.assertEqual(cli_status["stages"]["spec"]["status"], "blocked")
            self.assertEqual(cli_status["stages"]["spec"]["attempts"], 3)
            self.assertEqual(cli_status["acceptance_mapping"]["approval"], "not_approved")
            self.assertIn("REQ-008, REQ-009", cli_status["stop_gate"]["next_action"])
            self.assertIn("attempt limit", cli_status["stop_gate"]["next_action"].lower())
            self.assertIn("fresh run", cli_status["stop_gate"]["next_action"].lower())
            self.assertNotIn("recipe", cli_status["stop_gate"]["next_action"].lower())

            before_fourth = factory.store.load(run_id)
            callbacks: list[str] = []
            with self.assertRaisesRegex(StateError, "exhausted its 3-attempt budget"):
                factory.store.run_stage(
                    run_id,
                    "spec",
                    lambda _state: callbacks.append("worker"),
                    lambda _artifact, _state: callbacks.append("reviewer"),
                    retry_reason="review_feedback_applied",
                )
            self.assertEqual(callbacks, [])
            self.assertEqual(factory.store.load(run_id), before_fourth)

    @stops_at_a_block
    def test_structured_spec_repair_follows_recipe_bound_attempts_through_cli(self) -> None:
        recipe, requirements, findings, feedback_ids = self._structured_spec_repair_fixture()
        self.assertIn("repair_findings", workflow._SPEC_REVIEW_SCHEMA["properties"])
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = StructuredSpecRepairFlowAgent(
                findings_by_review=findings,
                feedback_ids_by_review=feedback_ids,
            )
            factory = workflow.Factory(repo, agent, recipe)
            run_id = factory.new_run()
            self._seed_spec_run(factory, run_id, requirements)

            for attempt in range(1, 4):
                code, stdout, stderr = self._cli_stage(
                    factory,
                    run_id,
                    "spec",
                    retry_reason="review_feedback_applied" if attempt > 1 else None,
                )
                self.assertNotEqual(code, 0, stdout + stderr)
                state = factory.store.load(run_id)
                latest = state["stages"]["spec"]["history"][-1]
                self.assertEqual(latest["status"], "blocked")
                self.assertEqual(latest["reviewer_verdict"], "BLOCK")
                self.assertEqual(latest["failed_check_ids"], [])
                self.assertEqual(len(state["checks"]["spec"]), 13)
                self.assertTrue(all(item["passed"] is True for item in state["checks"]["spec"]))
                self.assertEqual(
                    state["reviews"]["spec"]["reviewer_feedback_ids"],
                    feedback_ids[attempt - 1],
                )
                self.assertEqual(
                    factory.status(run_id)["acceptance_mapping"]["approval"],
                    "not_approved",
                )

            state = factory.store.load(run_id)
            raw_history = state["stages"]["spec"]["history"]
            internal_status = factory.status(run_id)
            internal_history = internal_status["stages"]["spec"]["history"]
            self.assertEqual([len(item["criteria"]) for item in agent.candidate_artifacts], [9, 18, 9])
            self.assertEqual(len({item["artifact_sha256"] for item in raw_history}), 3)
            self.assertEqual([item["status"] for item in raw_history], ["blocked"] * 3)
            self.assertEqual([item["reviewer_verdict"] for item in raw_history], ["BLOCK"] * 3)
            self.assertEqual(len(set(agent.worker_sessions)), 3)
            self.assertEqual(len(set(agent.reviewer_sessions)), 3)
            self.assertTrue(set(agent.worker_sessions).isdisjoint(agent.reviewer_sessions))

            for index, (raw, projected) in enumerate(
                zip(raw_history, internal_history, strict=True), start=1
            ):
                context = projected["spec_repair"]
                projection = raw["spec_mapping_projection"]
                self.assertEqual(raw["spec_repair_findings"], findings[index - 1])
                self.assertEqual(projection["approval"], "not_approved")
                self.assertEqual(context["attempt"], index)
                self.assertEqual(context["artifact_sha256"], raw["artifact_sha256"])
                self.assertEqual(context["review_sha256"], raw["review_sha256"])
                self.assertEqual(context["recipe_digest"], factory.recipe_digest)
                self.assertEqual(context["plan_sha256"], projection["plan_sha256"])
                expected_findings = []
                for finding in findings[index - 1]:
                    mapped = next(
                        row
                        for row in projection["requirements"]
                        if row["requirement_id"] == finding["requirement_id"]
                        and row["criterion_id"] == finding["criterion_id"]
                    )
                    expected_findings.append(
                        {**finding, "mapped_check_ids": mapped["check_ids"]}
                    )
                self.assertEqual(context["findings"], expected_findings)

            first_context = internal_history[0]["spec_repair"]
            second_context = internal_history[1]["spec_repair"]
            self.assertEqual(
                first_context["findings"][0],
                {
                    **findings[0][0],
                    "mapped_check_ids": ["legacy-save-reset"],
                },
            )
            rebound_ac002 = next(
                item for item in second_context["findings"] if item["criterion_id"] == "AC-002"
            )
            self.assertEqual(rebound_ac002["requirement_id"], "REQ-001")
            self.assertEqual(rebound_ac002["mapped_check_ids"], ["acceptance-002"])
            self.assertEqual(
                [
                    item["prior_attempt_feedback"]["spec_repair"]
                    for item in agent.worker_inputs[1:]
                ],
                [first_context, second_context],
            )
            for index in (1, 2):
                feedback = agent.worker_inputs[index]["prior_attempt_feedback"]
                self.assertEqual(feedback["attempt"], index)
                self.assertIn("spec_repair", feedback)
                self.assertIn(
                    "prior_attempt_feedback.spec_repair",
                    agent.worker_instructions[index],
                )
            self.assertIn(
                "the prior candidate text is not provided",
                agent.worker_instructions[2],
            )
            self.assertIn(
                "Do not guess a different requirement",
                agent.worker_instructions[2],
            )

            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            cli_status = json.loads(stdout)["status"]
            cli_history = cli_status["stages"]["spec"]["history"]
            self.assertEqual(len(cli_history), 3)
            for cli_attempt, internal_attempt in zip(
                cli_history, internal_history, strict=True
            ):
                self.assertEqual(cli_attempt["spec_repair"], internal_attempt["spec_repair"])
            next_action = cli_status["stop_gate"]["next_action"]
            self.assertIn("REQ-001/AC-001", next_action)
            self.assertIn("REQ-004/AC-004", next_action)
            self.assertIn("stages.spec.history[2].spec_repair.findings", next_action)
            for marker in (
                "synthetic-candidate-marker-",
                "synthetic-review-evidence-",
                "http.server",
                "python3",
            ):
                self.assertNotIn(marker, stdout)
            self.assertEqual(cli_status["acceptance_mapping"]["approval"], "not_approved")

            before_fourth = copy.deepcopy(factory.store.load(run_id))
            calls_before_fourth = (len(agent.worker_inputs), len(agent.reviewer_sessions))
            code, _stdout, _stderr = self._cli_stage(
                factory,
                run_id,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertNotEqual(code, 0)
            self.assertEqual(factory.store.load(run_id), before_fourth)
            self.assertEqual(
                (len(agent.worker_inputs), len(agent.reviewer_sessions)),
                calls_before_fourth,
            )

    @stops_at_a_block
    def test_spec_repair_preserves_review_gate_after_pass_failure_and_recipe_change(self) -> None:
        recipe, requirements, findings, feedback_ids = self._structured_spec_repair_fixture()
        self.assertIn("repair_findings", workflow._SPEC_REVIEW_SCHEMA["properties"])
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))

            passing_agent = StructuredSpecRepairFlowAgent(
                findings_by_review=[[]],
                feedback_ids_by_review=[[]],
                verdicts=["PASS"],
                candidate_counts=[9],
            )
            passing_factory = workflow.Factory(repo, passing_agent, recipe)
            passing_run = passing_factory.new_run()
            self._seed_spec_run(passing_factory, passing_run, requirements)
            approvals_before = copy.deepcopy(
                passing_factory.store.load(passing_run).get("operator_approvals", {})
            )
            code, _stdout, stderr = self._cli_stage(passing_factory, passing_run, "spec")
            self.assertEqual(code, 0, stderr)
            passed = passing_factory.store.load(passing_run)
            self.assertEqual(passed["stages"]["spec"]["status"], "passed")
            self.assertEqual(passed["reviews"]["spec"]["verdict"], "PASS")
            self.assertNotEqual(
                passed["reviews"]["spec"]["session_id"],
                passed["stages"]["spec"]["artifact"]["agent"]["session_id"],
            )
            self.assertEqual(len(passed["checks"]["spec"]), 13)
            self.assertTrue(all(item["passed"] is True for item in passed["checks"]["spec"]))
            self.assertEqual(passed.get("operator_approvals", {}), approvals_before)
            self.assertEqual(
                passing_factory.status(passing_run)["acceptance_mapping"]["approval"],
                "approved",
            )

            retry_agent = StructuredSpecRepairFlowAgent(
                findings_by_review=[findings[0], []],
                feedback_ids_by_review=[feedback_ids[0], []],
                verdicts=["BLOCK", "PASS"],
                candidate_counts=[9, 9, 9],
                worker_failures={2},
            )
            retry_factory = workflow.Factory(repo, retry_agent, recipe)
            retry_run = retry_factory.new_run()
            self._seed_spec_run(retry_factory, retry_run, requirements)
            code, _stdout, _stderr = self._cli_stage(retry_factory, retry_run, "spec")
            self.assertNotEqual(code, 0)
            first_context = retry_factory.status(retry_run)["stages"]["spec"]["history"][0][
                "spec_repair"
            ]
            code, _stdout, _stderr = self._cli_stage(
                retry_factory,
                retry_run,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertNotEqual(code, 0)
            retry_status = retry_factory.status(retry_run)
            self.assertEqual(
                [item["status"] for item in retry_status["stages"]["spec"]["history"]],
                ["blocked", "failed"],
            )
            self.assertNotIn(
                "spec_repair", retry_status["stages"]["spec"]["history"][1]
            )
            code, _stdout, stderr = self._cli_stage(
                retry_factory,
                retry_run,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertEqual(code, 0, stderr)
            retry_feedback = retry_agent.worker_inputs[2]["prior_attempt_feedback"]
            self.assertEqual(retry_feedback["attempt"], 1)
            self.assertEqual(retry_feedback["spec_repair"], first_context)
            self.assertEqual(
                retry_factory.store.load(retry_run)["stages"]["spec"]["status"],
                "passed",
            )

            old_recipe_agent = StructuredSpecRepairFlowAgent(
                findings_by_review=[findings[0]],
                feedback_ids_by_review=[feedback_ids[0]],
                candidate_counts=[9],
            )
            old_recipe_factory = workflow.Factory(repo, old_recipe_agent, recipe)
            old_recipe_run = old_recipe_factory.new_run()
            self._seed_spec_run(old_recipe_factory, old_recipe_run, requirements)
            code, _stdout, _stderr = self._cli_stage(
                old_recipe_factory, old_recipe_run, "spec"
            )
            self.assertNotEqual(code, 0)
            old_context = old_recipe_factory.status(old_recipe_run)["stages"]["spec"][
                "history"
            ][0]["spec_repair"]

            changed_recipe = copy.deepcopy(recipe)
            next(
                item
                for item in changed_recipe["checks"]
                if item["id"] == "legacy-save-reset"
            )["description"] = "Different synthetic acceptance contract."
            new_recipe_agent = StructuredSpecRepairFlowAgent(
                findings_by_review=[findings[0]],
                feedback_ids_by_review=[feedback_ids[0]],
                candidate_counts=[9],
            )
            new_recipe_factory = workflow.Factory(repo, new_recipe_agent, changed_recipe)
            self.assertNotEqual(old_recipe_factory.recipe_digest, new_recipe_factory.recipe_digest)
            code, _stdout, _stderr = self._cli_stage(
                new_recipe_factory,
                old_recipe_run,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertNotEqual(code, 0)
            retry_input = new_recipe_agent.worker_inputs[0]["prior_attempt_feedback"]
            self.assertNotIn("spec_repair", retry_input)
            self.assertNotIn(
                "prior_attempt_feedback.spec_repair", new_recipe_agent.worker_instructions[0]
            )
            new_context = new_recipe_factory.status(old_recipe_run)["stages"]["spec"][
                "history"
            ][1]["spec_repair"]
            self.assertEqual(new_context["recipe_digest"], new_recipe_factory.recipe_digest)
            self.assertNotEqual(new_context["recipe_digest"], old_context["recipe_digest"])

    @stops_at_a_block
    def test_spec_block_with_only_an_invalid_id_keeps_its_structured_findings(self) -> None:
        recipe, requirements, findings, _feedback_ids = self._structured_spec_repair_fixture()
        with tempfile.TemporaryDirectory() as td:
            agent = StructuredSpecRepairFlowAgent(
                findings_by_review=[findings[0]],
                feedback_ids_by_review=[["src/other.py"]],
                candidate_counts=[9],
            )
            factory = workflow.Factory(_repository(Path(td)), agent, recipe)
            run_id = factory.new_run()
            self._seed_spec_run(factory, run_id, requirements)
            code, _stdout, _stderr = self._cli_stage(factory, run_id, "spec")
            self.assertNotEqual(code, 0)
            entry = factory.store.load(run_id)["stages"]["spec"]["history"][-1]
            self.assertEqual(entry["status"], "blocked")
            # As with an empty list, the validated findings supply the retry IDs.
            self.assertEqual(entry["feedback_ids"], ["AC-002"])
            self.assertEqual(entry["feedback_status"], "identified")
            self.assertEqual(entry["spec_repair_findings"], findings[0])

    @stops_at_a_block
    def test_legacy_spec_block_without_repair_context_can_retry_normally(self) -> None:
        class LegacyFlatBlockAgent(SpecRepairAgent):
            def respond(self, stage, role, instructions, data, schema):
                if stage == "spec" and role == "worker":
                    artifact, metadata = super().respond(
                        stage, role, instructions, data, schema
                    )
                    artifact["summary"] = "Synthetic legacy-format candidate."
                    return artifact, metadata
                if stage == "spec" and role == "reviewer":
                    self.calls.append((stage, role))
                    self.instructions.append(instructions)
                    self.schemas.append(schema)
                    response = {
                        "verdict": "BLOCK",
                        "evidence": ["Synthetic legacy-format review evidence."],
                        "reason_code": "requirement_mismatch",
                        "feedback_ids": ["AC-001", "REQ-001"],
                    }
                    if "repair_findings" in schema.get("properties", {}):
                        response["repair_findings"] = []
                    if "prior_block_resolution" in schema.get("properties", {}):
                        response["prior_block_resolution"] = _prior_block_resolution(data, response["verdict"])
                    return response, {"session_id": "legacy-format-reviewer"}
                return super().respond(stage, role, instructions, data, schema)

        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = LegacyFlatBlockAgent()
            factory = workflow.Factory(repo, agent, _recipe())
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec")

            code, _stdout, _stderr = self._cli_stage(factory, run_id, "spec")
            self.assertNotEqual(code, 0)
            blocked = factory.store.load(run_id)
            history_entry = blocked["stages"]["spec"]["history"][0]
            self.assertEqual(blocked["reviews"]["spec"]["verdict"], "BLOCK")
            self.assertEqual(
                blocked["reviews"]["spec"]["feedback_ids"], ["AC-001", "REQ-001"]
            )
            self.assertNotIn("spec_repair_findings", history_entry)
            self.assertNotIn("spec_repair_binding", history_entry)

            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            status = json.loads(stdout)["status"]
            projected = status["stages"]["spec"]["history"][0]
            self.assertNotIn("spec_repair", projected)
            self.assertEqual(
                status["stages"]["spec"]["review"]["feedback_ids"],
                ["AC-001", "REQ-001"],
            )
            self.assertNotIn("gap_kind", stdout)
            self.assertNotIn("missing_scenario", stdout)

            retry_agent = SpecRepairAgent()
            factory.agents = retry_agent
            code, _stdout, stderr = self._cli_stage(
                factory,
                run_id,
                "spec",
                retry_reason="review_feedback_applied",
            )
            self.assertEqual(code, 0, stderr)
            prior_feedback = retry_agent.inputs[0]["prior_attempt_feedback"]
            self.assertEqual(prior_feedback["feedback_ids"], ["AC-001", "REQ-001"])
            self.assertNotIn("spec_repair", prior_feedback)
            self.assertNotIn(
                "prior_attempt_feedback.spec_repair", retry_agent.instructions[0]
            )
            final = factory.store.load(run_id)
            self.assertEqual(final["stages"]["spec"]["status"], "passed")
            self.assertEqual(
                final["stages"]["spec"]["history"][0]["reviewer_verdict"], "BLOCK"
            )
            self.assertNotIn(
                "spec_repair_findings", final["stages"]["spec"]["history"][0]
            )

    def test_spec_worker_budget_accounts_for_reserved_business_rule_criteria(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = SpecRepairAgent()
            factory = workflow.Factory(repo, agent, _recipe())
            run_id = factory.new_run()
            requirements = _requirements(("REQ-001", "REQ-002"))
            self._seed_before(factory, run_id, "spec", requirements)
            state = factory.store.load(run_id)
            bundle = {
                "plans": [
                    {
                        "criterion_id": "AC-990",
                        "requirement_id": "REQ-001",
                        "predicate": {
                            "currency": "USD",
                            "min_minor": 0,
                            "max_minor": 100,
                            "limit_minor": 50,
                        },
                        "acceptance": {"check_id": "acceptance-fixture"},
                    }
                ]
            }
            with (
                patch.object(factory, "_pinned_business_rule_bundle", return_value=(bundle, [])),
                patch.object(factory, "_business_rule_recipe_check_ids", return_value=["acceptance-fixture"]),
                patch.object(
                    factory,
                    "_business_rule_reserved_ids",
                    return_value=(["REQ-001"], ["AC-990"]),
                ),
            ):
                factory._spec(state, run_id=run_id)

            self.assertEqual(
                agent.inputs[0]["acceptance_criteria_budget"],
                {
                    "total_maximum": 40,
                    "reserved_business_rule_criteria": 1,
                    "candidate_maximum": 39,
                },
            )
            self.assertEqual(agent.schemas[0]["properties"]["criteria"]["maxItems"], 39)
            self.assertEqual(
                agent.inputs[0]["coverage_checklist"][0]["reserved_criterion_id"],
                "AC-990",
            )

    def test_requirements_mismatch_feedback_uses_current_candidate_ids_and_keeps_missing_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            for scoped in (False, True):
                with self.subTest(scoped=scoped):
                    candidate_factory, candidate_agent = self._factory(
                        repo, "BLOCK", "requirement_mismatch"
                    )
                    candidate_agent.feedback_ids = ["REQ-001"]
                    candidate_run = candidate_factory.new_run()
                    self._seed_before(candidate_factory, candidate_run, "requirements")
                    if scoped:
                        candidate_factory._self_host_grant = SimpleNamespace(
                            paths=("README.md",)
                        )
                        pinned_blob = workflow.sources.git_run(
                            repo.root, "rev-parse", "HEAD:README.md"
                        ).stdout.decode("ascii").strip()
                        candidate_factory._scoped_source_context = (
                            lambda _run_id, _revision: [
                                {
                                    "path": "README.md",
                                    "blob": pinned_blob,
                                    "content": "# Fixture\n",
                                }
                            ]
                        )
                    candidate_state, _status, _public = self._run_blocked(
                        candidate_factory,
                        candidate_agent,
                        candidate_run,
                        "requirements",
                        _requirements(),
                    )
                    prompt = candidate_agent.instructions["requirements"]
                    self.assertIn("When returning reason_code `requirement_mismatch`", prompt)
                    self.assertIn("provenance `candidate_requirement`", prompt)
                    self.assertIn("leave `feedback_ids` empty", prompt)
                    self.assertIn("never invent an ID", prompt)
                    self.assertIn("insufficient_context:", prompt)
                    self.assertIn("approved requirement ID", prompt)
                    self.assertEqual(
                        [
                            item
                            for item in candidate_agent.data["requirements"]["feedback_registry"]
                            if item["provenance"] == "candidate_requirement"
                        ],
                        [{"id": "REQ-001", "provenance": "candidate_requirement"}],
                    )
                    self.assertEqual(
                        candidate_state["reviews"]["requirements"]["reason_code"],
                        "requirement_mismatch",
                    )
                    self.assertEqual(
                        candidate_state["reviews"]["requirements"]["feedback_ids"],
                        ["REQ-001"],
                    )

            missing_factory, missing_agent = self._factory(
                repo, "BLOCK", "requirement_mismatch"
            )
            missing_run = missing_factory.new_run()
            self._seed_before(missing_factory, missing_run, "requirements")
            missing_state, _status, _public = self._run_blocked(
                missing_factory,
                missing_agent,
                missing_run,
                "requirements",
                _requirements(),
            )
            self.assertEqual(
                missing_state["reviews"]["requirements"]["verdict"], "BLOCK"
            )
            self.assertEqual(
                missing_state["reviews"]["requirements"]["reason_code"],
                "requirement_mismatch",
            )
            self.assertEqual(
                missing_state["reviews"]["requirements"]["feedback_ids"], []
            )

    def test_requirements_block_without_a_known_reason_keeps_the_earlier_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            factory, agent = self._factory(_repository(Path(td)), "BLOCK", "requirement_mismatch")
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "requirements")
            self._run_blocked(factory, agent, run_id, "requirements", _requirements(("REQ-001",)))
            agent.reason_code = "UNTRUSTED_REASON"
            agent.feedback_ids = ["REQ-002"]
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.store.run_stage(
                    run_id,
                    "requirements",
                    lambda _state: _requirements(("REQ-002",)),
                    lambda candidate, state: factory._review("requirements", candidate, state, run_id),
                    retry_reason="independent_evidence_added",
                )
            state = factory.store.load(run_id)
            entry = state["stages"]["requirements"]["history"][-1]
            self.assertEqual(entry["reason_code"], "requirement_mismatch")
            self.assertEqual(entry["feedback_ids"], ["REQ-002"])
            self.assertEqual(entry["requirement_repair"]["findings"], [])
            self.assertNotIn("UNTRUSTED_REASON", json.dumps(state))
            code, _stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)

    def test_requirements_mismatch_rejects_approved_ids_collisions_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))

            prior_factory, prior_agent = self._factory(
                repo, "BLOCK", "requirement_mismatch"
            )
            prior_agent.feedback_ids = ["REQ-001"]
            prior_run = prior_factory.new_run()
            self._seed_before(prior_factory, prior_run, "requirements")
            first_state, _status, _public = self._run_blocked(
                prior_factory,
                prior_agent,
                prior_run,
                "requirements",
                _requirements(("REQ-001",)),
            )
            self.assertEqual(
                first_state["reviews"]["requirements"]["feedback_ids"], ["REQ-001"]
            )

            with self.assertRaisesRegex(StateError, "blocked by review"):
                prior_factory.store.run_stage(
                    prior_run,
                    "requirements",
                    lambda _state: _requirements(("REQ-002",)),
                    lambda candidate, state: prior_factory._review(
                        "requirements", candidate, state, prior_run
                    ),
                    retry_reason="review_feedback_applied",
                )
            history_state = prior_factory.store.load(prior_run)
            history_review = history_state["reviews"]["requirements"]
            self.assertEqual(history_state["stages"]["requirements"]["attempts"], 2)
            self.assertEqual(history_review["verdict"], "BLOCK")
            self.assertEqual(history_review["reason_code"], "requirement_mismatch")
            self.assertEqual(history_review["feedback_ids"], [])
            self.assertEqual(history_review["feedback_status"], "unidentified")
            self.assertEqual(
                prior_agent.data["requirements"]["prior_attempt_feedback"]["feedback_ids"],
                ["REQ-001"],
            )
            self.assertEqual(
                [
                    item
                    for item in prior_agent.data["requirements"]["feedback_registry"]
                    if item["provenance"] == "candidate_requirement"
                ],
                [{"id": "REQ-002", "provenance": "candidate_requirement"}],
            )

            registry_cases = (
                (
                    "approved-only",
                    ["REQ-001"],
                    [
                        {"id": "REQ-001", "provenance": "approved_requirement"},
                        {"id": "REQ-002", "provenance": "candidate_requirement"},
                    ],
                    ("REQ-002",),
                ),
                (
                    "mixed",
                    ["REQ-002", "REQ-001"],
                    [
                        {"id": "REQ-001", "provenance": "approved_requirement"},
                        {"id": "REQ-002", "provenance": "candidate_requirement"},
                    ],
                    ("REQ-002",),
                ),
                (
                    "provenance-collision",
                    ["REQ-002"],
                    [
                        {"id": "REQ-002", "provenance": "approved_requirement"},
                        {"id": "REQ-002", "provenance": "candidate_requirement"},
                    ],
                    ("REQ-002",),
                ),
                (
                    "duplicate-candidate-id",
                    ["REQ-002"],
                    [{"id": "REQ-002", "provenance": "candidate_requirement"}],
                    ("REQ-002", "REQ-002"),
                ),
            )
            for label, feedback_ids, registry, requirement_ids in registry_cases:
                with self.subTest(case=label):
                    factory, agent = self._factory(
                        repo, "BLOCK", "requirement_mismatch"
                    )
                    agent.feedback_ids = feedback_ids
                    run_id = factory.new_run()
                    self._seed_before(factory, run_id, "requirements")
                    with patch.object(
                        workflow,
                        "_review_feedback_registry",
                        return_value=registry,
                    ):
                        state, _status, _public = self._run_blocked(
                            factory,
                            agent,
                            run_id,
                            "requirements",
                            _requirements(requirement_ids),
                        )
                    review = state["reviews"]["requirements"]
                    self.assertEqual(review["verdict"], "BLOCK")
                    self.assertEqual(review["reason_code"], "requirement_mismatch")
                    self.assertEqual(review["feedback_ids"], [])
                    self.assertEqual(review["feedback_status"], "unidentified")

    def test_real_cli_status_shows_approved_mapping_before_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            factory, _agent = self._factory(repo, "PASS", "none")
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec")
            self._seed_passed(factory, run_id, "spec", _spec(mapped=True))

            code, stdout, stderr = self._cli_status(factory, run_id)

            self.assertEqual(code, 0, stderr)
            status = json.loads(stdout)["status"]
            mapping = status["acceptance_mapping"]
            self.assertEqual(mapping["status"], "approved")
            self.assertEqual(mapping["approval"], "approved")
            self.assertEqual(mapping["mapping_status"], "evaluated")
            self.assertEqual(mapping["plan_status"], "bound")
            self.assertEqual(mapping["recipe_digest"], factory.recipe_digest)
            self.assertEqual(
                mapping["requirements"],
                [
                    {
                        "requirement_id": "REQ-001",
                        "criterion_id": "AC-001",
                        "check_ids": ["acceptance-fixture"],
                    }
                ],
            )
            self.assertEqual(status["stages"]["verify"]["status"], "pending")

            stale_spec = _spec(mapped=True)
            stale_spec["acceptance_plan_sha256"] = "f" * 64
            stale_mapping = workflow.Factory._status_acceptance_mapping(
                {
                    "stages": {
                        "requirements": {"artifact": _requirements()},
                        "spec": {
                            "status": "passed",
                            "attempts": 1,
                            "artifact": stale_spec,
                            "artifact_sha256": "a" * 64,
                        },
                    }
                }
            )
            self.assertEqual(stale_mapping["status"], "unavailable")
            self.assertEqual(stale_mapping["reason"], "approved_spec_mapping_invalid")

    @stops_at_a_block
    def test_empty_configured_acceptance_checks_block_spec_without_bound_status_or_preview(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            agent = EmptyAcceptanceSpecAgent("PASS", "none")
            invalid_recipe = _recipe()
            invalid_recipe["checks"] = [
                item
                for item in invalid_recipe["checks"]
                if item["category"] != "acceptance"
            ]
            factory = workflow.Factory(repo, agent, invalid_recipe)
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "spec")
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.run_stage(run_id, "spec")

            before_status = factory.store.load(run_id)
            self.assertEqual(
                [item["id"] for item in before_status["checks"]["spec"] if not item["passed"]],
                ["acceptance_test_mapping"],
            )
            self.assertEqual(
                before_status["reviews"]["spec"]["reason_code"],
                "missing_acceptance_mapping",
            )
            self.assertEqual(agent.calls, [("spec", "worker"), ("spec", "reviewer")])
            code, stdout, stderr = self._cli_status(factory, run_id)
            self.assertEqual(code, 0, stderr)
            cli_status = json.loads(stdout)["status"]
            mapping = cli_status["acceptance_mapping"]
            self.assertEqual(mapping["status"], "unavailable")
            self.assertEqual(mapping["approval"], "not_approved")
            self.assertEqual(mapping["plan_status"], "unavailable")
            self.assertEqual(mapping["reason"], "blocked_spec_mapping_unavailable")
            self.assertEqual(cli_status["stop_gate"]["reason"], "spec_review_blocked")
            self.assertEqual(factory.store.load(run_id), before_status)

            with (
                patch.object(workflow.branch, "validate_edits") as validate_edits,
                patch.object(workflow.branch, "create_review_branch") as create_branch,
                patch.object(workflow.branch, "export_snapshot") as export_snapshot,
                patch.object(workflow.preview, "deployment") as deployment,
            ):
                with self.assertRaisesRegex(
                    workflow.WorkflowError,
                    "Preview recipe must include static, acceptance, and red_team checks",
                ):
                    factory._preview(run_id, factory.store.load(run_id))
            validate_edits.assert_not_called()
            create_branch.assert_not_called()
            export_snapshot.assert_not_called()
            deployment.assert_not_called()

    def test_missing_requirement_coverage_is_distinct_from_check_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            factory, agent = self._factory(repo, "PASS", "none")
            run_id = factory.new_run()
            seeded_requirements = _requirements(("REQ-001", "REQ-002"))
            self._seed_before(factory, run_id, "spec", seeded_requirements)
            state, _internal, public = self._run_blocked(
                factory,
                agent,
                run_id,
                "spec",
                _spec(mapped=True, requirement_id="REQ-002"),
            )
            failed = [
                item["id"] for item in state["checks"]["spec"] if item["passed"] is False
            ]
            self.assertEqual(failed, ["coverage:REQ-001"])
            self.assertEqual(state["reviews"]["spec"]["reason_code"], "requirement_mismatch")
            self.assertEqual(public["review"]["reason_code"], "requirement_mismatch")

            recipe = workflow.preview.normalize_recipe(_recipe())
            verify_checks, _coverage = workflow.Factory._check_coverage(
                _spec(mapped=True), recipe, []
            )
            acceptance_coverage = next(
                item for item in verify_checks if item["id"] == "coverage:AC-001"
            )
            self.assertFalse(acceptance_coverage["passed"])
            self.assertEqual(
                workflow.Factory._reason_code_for_checks("verify", [acceptance_coverage]),
                "missing_acceptance_mapping",
            )

    def test_stage_contract_covers_every_internal_reason_classifier_output(self) -> None:
        self.assertEqual(set(workflow.STAGE_REVIEW_REASON_CODES), set(STAGES))
        cases = [
            ("analyze", "windows_paths", "other"),
            ("graph", "graph_revision", "other"),
            ("requirements", "stable_requirement_ids", "other"),
            ("spec", "acceptance_test_mapping", "missing_acceptance_mapping"),
            ("spec", "coverage:REQ-001", "requirement_mismatch"),
            ("spec", "lean_decision", "other"),
            ("implement", "reviewed_proposed_edits", "unsafe_edit"),
            ("preview", "branch_parent", "branch_mismatch"),
            ("preview", "snapshot_manifest", "snapshot_mismatch"),
            ("preview", "preview_health", "other"),
            ("preview", "scoped_delta", "other"),
            ("preview", "scoped_recipe_image", "other"),
            ("preview", "scoped_binding", "other"),
            ("verify", "test:acceptance-fixture", "failed_check"),
            ("verify", "coverage:AC-001", "missing_acceptance_mapping"),
            ("verify", "same_snapshot", "snapshot_mismatch"),
            ("verify", "same_recipe", "other"),
            ("report", "report_is_local_and_bounded", "report_mismatch"),
        ]
        for stage, check_id, expected in cases:
            with self.subTest(stage=stage, check_id=check_id):
                code = workflow.Factory._reason_code_for_checks(stage, [{"id": check_id}])
                self.assertEqual(code, expected)
                self.assertIn(code, workflow.STAGE_REVIEW_REASON_CODES[stage])
                self.assertEqual(workflow._canonical_review_reason_code(stage, code), code)

        for stage in STAGES:
            for code in set(workflow.REVIEW_REASON_CODES) - {"none"}:
                expected = (
                    code
                    if code in workflow.STAGE_REVIEW_REASON_CODES[stage]
                    else workflow.OUT_OF_STAGE_REVIEW_REASON
                )
                with self.subTest(stage=stage, code=code):
                    self.assertEqual(workflow._canonical_review_reason_code(stage, code), expected)

    def test_snapshot_mismatch_is_read_from_persisted_status_and_projected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            factory, agent = self._factory(repo, "PASS", "none")
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "preview")
            candidate = {
                "revision": repo.revision,
                "branch": "factory/" + run_id,
                "snapshot_manifest": [],
                "snapshot_digest": "0" * 64,
                "health": {"status": "healthy"},
                "host_proxy": {"status": "loopback_bind_checked"},
            }
            persisted, internal, public = self._run_blocked(
                factory, agent, run_id, "preview", candidate
            )
            self.assertEqual(
                persisted["reviews"]["preview"]["reason_code"], "snapshot_mismatch"
            )
            self.assertEqual(internal["review"]["reason_code"], "snapshot_mismatch")
            self.assertEqual(public["review"]["reason_code"], "snapshot_mismatch")

    def test_preview_branch_and_health_failures_use_accurate_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            branch_factory, branch_agent = self._factory(repo, "PASS", "none")
            branch_run = branch_factory.new_run()
            self._seed_before(branch_factory, branch_run, "preview")
            branch_candidate = {
                "revision": repo.revision,
                "branch": "factory/" + ("0" * 32 if branch_run != "0" * 32 else "1" * 32),
                "snapshot_manifest": [],
                "snapshot_digest": workflow._canonical_digest([]),
                "health": {"status": "healthy"},
                "host_proxy": {"status": "loopback_bind_checked"},
            }
            branch_state, _branch_status, branch_public = self._run_blocked(
                branch_factory, branch_agent, branch_run, "preview", branch_candidate
            )
            self.assertEqual(
                [item["id"] for item in branch_state["checks"]["preview"] if not item["passed"]],
                ["branch_parent"],
            )
            self.assertEqual(branch_public["review"]["reason_code"], "branch_mismatch")

            health_factory, health_agent = self._factory(repo, "PASS", "none")
            health_run = health_factory.new_run()
            self._seed_before(health_factory, health_run, "preview")
            health_candidate = {
                "revision": repo.revision,
                "branch": "factory/" + health_run,
                "snapshot_manifest": [],
                "snapshot_digest": workflow._canonical_digest([]),
                "health": {"status": "unhealthy"},
                "host_proxy": {"status": "loopback_bind_checked"},
            }
            health_state, _health_status, health_public = self._run_blocked(
                health_factory, health_agent, health_run, "preview", health_candidate
            )
            self.assertEqual(
                [item["id"] for item in health_state["checks"]["preview"] if not item["passed"]],
                ["preview_health"],
            )
            self.assertEqual(health_public["review"]["reason_code"], "other")

    def test_scoped_binding_failure_is_not_a_snapshot_mismatch(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as td:
            repo = _repository(Path(td))
            factory, agent = self._factory(repo, "PASS", "none")
            run_id = factory.new_run()
            self._seed_before(factory, run_id, "preview")
            state = factory.store.load(run_id)
            implementation = state["stages"]["implement"]["artifact"]
            implementation["scoped_delta"] = [{"path": "README.md"}]
            implementation["scoped_delta_sha256"] = "a" * 64
            grant = SimpleNamespace(
                paths=["README.md"],
                recipe_sha256=factory.recipe_digest,
                image_id=_IMAGE,
                issue_sha256="b" * 64,
                runner_sha256="c" * 64,
            )
            factory._self_host_grant = grant
            candidate = {
                "revision": repo.revision,
                "branch": "factory/" + run_id,
                "snapshot_manifest": [],
                "snapshot_digest": workflow._canonical_digest([]),
                "acceptance_plan_sha256": workflow.spec_acceptance_plan_digest(
                    state["stages"]["spec"]["artifact"],
                    state["stages"]["requirements"]["artifact"],
                ),
                "health": {"status": "healthy", "image_id": _IMAGE},
                "host_proxy": {"status": "loopback_bind_checked"},
                "scoped_delta": implementation["scoped_delta"],
                "scoped_delta_sha256": implementation["scoped_delta_sha256"],
                "recipe_digest": grant.recipe_sha256,
                "image_id": grant.image_id,
                "scope_sha256": workflow._canonical_digest(sorted(grant.paths)),
                "issue_sha256": "d" * 64,
                "runner_sha256": grant.runner_sha256,
            }
            review = factory._review("preview", candidate, state, run_id)
            self.assertEqual(
                [item["id"] for item in review["checks"] if not item["passed"]],
                ["scoped_binding"],
            )
            self.assertEqual(review["verdict"], "BLOCK")
            self.assertEqual(review["reason_code"], "other")
            self.assertEqual(agent.calls, [("preview", "reviewer")])

    def test_status_projection_accepts_all_emitted_reasons_and_omits_malformed_values(self) -> None:
        self.assertEqual(
            workflow.PUBLIC_REVIEW_REASON_CODES,
            frozenset(workflow.REVIEW_REASON_CODES)
            | {workflow.OUT_OF_STAGE_REVIEW_REASON},
        )
        for code in workflow.PUBLIC_REVIEW_REASON_CODES:
            with self.subTest(code=code):
                status = cli._safe_status(
                    {
                        "stages": {
                            "analyze": {
                                "status": "blocked",
                                "attempts": 1,
                                "review": {
                                    "verdict": "BLOCK",
                                    "session_id": "legacy-review",
                                    "reason_code": code,
                                    "feedback_ids": [],
                                },
                            }
                        }
                    }
                )
                self.assertEqual(
                    status["stages"]["analyze"]["review"]["reason_code"], code
                )

        malformed = cli._safe_status(
            {
                "stages": {
                    "analyze": {
                        "status": "blocked",
                        "attempts": 1,
                        "review": {
                            "verdict": "BLOCK",
                            "session_id": "legacy-review",
                            "reason_code": "unrecognized private value",
                        },
                    }
                }
            }
        )
        self.assertNotIn("reason_code", malformed["stages"]["analyze"]["review"])

    def test_legacy_status_and_retry_reasons_are_normalized_without_mutating_state(self) -> None:
        self.assertEqual(
            workflow._status_review_reason(
                "analyze", {"verdict": "BLOCK", "reason_code": "report_mismatch"}
            ),
            workflow.OUT_OF_STAGE_REVIEW_REASON,
        )
        self.assertEqual(
            workflow._status_review_reason("analyze", {"verdict": "BLOCK"}), "other"
        )
        self.assertIsNone(
            workflow._status_review_reason(
                "analyze", {"verdict": "BLOCK", "reason_code": "unrecognized"}
            )
        )
        self.assertEqual(
            workflow._status_review_reason(
                "analyze", {"verdict": "PASS", "reason_code": "report_mismatch"}
            ),
            "none",
        )
        state = {
            "reviews": {
                "analyze": {"verdict": "BLOCK", "reason_code": "report_mismatch", "checks": []}
            },
            "stages": {"analyze": {"attempts": 1}},
        }
        feedback = workflow.Factory._retry_feedback(state, "analyze")
        self.assertEqual(feedback["reason_code"], workflow.OUT_OF_STAGE_REVIEW_REASON)
        self.assertEqual(state["reviews"]["analyze"]["reason_code"], "report_mismatch")

    def test_response_schema_accepts_known_reason_codes_but_not_projection_code(self) -> None:
        enum = set(workflow._REVIEW_SCHEMA["properties"]["reason_code"]["enum"])
        self.assertEqual(enum, set(workflow.REVIEW_REASON_CODES))
        self.assertIn("snapshot_mismatch", enum)
        self.assertNotIn(workflow.OUT_OF_STAGE_REVIEW_REASON, enum)


_NUMBERED_BODY = """Background of the synthetic widget.

1. While the lamp is warming, the panel shows "warming". After it is ready, the panel shows "ready".
2. 停止中は灰色にする。再開後は、
   緑に戻す。
   - ボタンは一つだけ。

Notes that are not numbered.
"""


# The requirements reviewer gets the numbered Issue items split into statements (#256).
class NumberedIssueItemsTests(unittest.TestCase):
    def test_items_are_split_into_sentences_and_lines(self):
        self.assertEqual(
            workflow._numbered_issue_items(_NUMBERED_BODY),
            [
                {"item": "1", "statements": [
                    'While the lamp is warming, the panel shows "warming".',
                    'After it is ready, the panel shows "ready".',
                ]},
                {"item": "2", "statements": ["停止中は灰色にする。", "再開後は、緑に戻す。", "ボタンは一つだけ。"]},
            ],
        )

    def test_other_text_is_not_an_item(self):
        body = "1.5 seconds is the limit.\n```\n1. code\n```\n- a bullet\n"
        self.assertEqual(workflow._numbered_issue_items(body), [])

    def test_heading_items_keep_their_section(self):
        body = "### 1. Lamp\n\nShows red. Then green.\n\n### 2. Bell\n\nRings once.\n\n## Other\n\nNo.\n"
        self.assertEqual(
            [item["statements"] for item in workflow._numbered_issue_items(body)],
            [["Lamp", "Shows red.", "Then green."], ["Bell", "Rings once."]],
        )

    def test_abbreviations_and_versions_do_not_split(self):
        [item] = workflow._numbered_issue_items("1) Use a colour, e.g. red, from 1.5 on.")
        self.assertEqual(item["statements"], ["Use a colour, e.g. red, from 1.5 on."])

    def test_a_statement_that_the_credential_screen_would_read_is_left_out(self):
        body = "1. 設定を読み込む\n・token: 'session-id' は画面に出さない\n"
        self.assertFalse(workflow.sources._contains_obvious_secret(workflow._json_text({"body": body})))

        items = workflow._numbered_issue_items(body)

        self.assertEqual(items, [{"item": "1", "statements": ["設定を読み込む"]}])
        self.assertFalse(workflow.sources._contains_obvious_secret(
            workflow._json_text({"numbered_issue_items": items})
        ))

    def test_an_omitted_range_ends_a_code_fence(self):
        body = "```\nunclosed\n[omitted body range]\n1. Still an item.\n"
        self.assertEqual(
            workflow._numbered_issue_items(body), [{"item": "1", "statements": ["Still an item."]}]
        )

    def test_a_fence_closes_only_with_its_own_character_and_length(self):
        body = "````\n```\n~~~~\n1. Code.\n`````\n2. Text.\n~~~\n```\n3. Code.\n~~~ not a close\n~~~\n4. Text.\n"
        self.assertEqual([item["item"] for item in workflow._numbered_issue_items(body)], ["2", "4"])

    def test_statements_that_the_issue_marks_out_of_scope_are_not_split_out(self):
        body = (
            "1. The lamp shows red.\n   - 対象外: a buzzer.\n   - It blinks once.\n"
            "2. Out of scope: a remote switch.\n3. 対象外:\n   - Listed under a bare label.\n\n"
            "## 対象外\n\n4. A dimmer. A timer.\n\n## Notes\n\n5. Keep the old colours.\n"
        )

        self.assertEqual(
            workflow._numbered_issue_items(body),
            [
                {"item": "1", "statements": ["The lamp shows red.", "It blinks once."]},
                # The host does not mark the list under a bare label, so it stays a requirement.
                {"item": "3", "statements": ["Listed under a bare label."]},
                {"item": "5", "statements": ["Keep the old colours."]},
            ],
        )

    def test_a_very_long_body_is_bounded(self):
        body = "".join(f"{number}. " + "Synthetic sentence. " * 20 + "\n" for number in range(1, 200))
        items = workflow._numbered_issue_items(body)
        self.assertTrue(items)
        self.assertLessEqual(len(workflow._json_text(items).encode()), workflow.MAX_NUMBERED_ITEMS_JSON_BYTES)


class _NumberedItemAgents(refusal._QueueAgents):
    """A reviewer that blocks when a statement of a numbered item has no requirement."""

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage != "requirements" or role != "reviewer":
            return response, metadata
        texts = " ".join(item["text"] for item in data["artifact"]["requirements"])
        items = data["prerequisites"].get("numbered_issue_items", [])
        missing = [
            statement for item in items for statement in item["statements"]
            if statement.count('"') == 2 and statement.split('"')[1] not in texts
        ]
        if missing:
            response = {**response, "verdict": "BLOCK", "reason_code": "requirement_mismatch",
                        "evidence": ["A statement of item 1 has no requirement."]}
        return response, metadata


class RequirementsReviewEndToEndTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text

    def setUp(self):
        skips_premise_check(self)
        refusal.WorkerRefusalTests.setUp(self)
        self.issue["body"] = (
            '1. While the lamp is warming, the panel shows "warming". '
            'After it is ready, the panel shows "ready".\n'
        )

    def review(self, *texts):
        factory, run_id = refusal.WorkerRefusalTests.factory(self, [])
        factory.agents = _NumberedItemAgents([])
        state = factory.store.load(run_id)
        artifact = {
            "summary": "Synthetic.",
            "requirements": [
                {"id": f"REQ-{number:03d}", "text": text, "source": "issue", "evidence_paths": ["README.md"]}
                for number, text in enumerate(texts, start=1)
            ],
            "open_questions": [],
        }
        review = factory._review("requirements", artifact, state, run_id)
        [call] = factory.agents.calls
        return review, call

    def test_a_dropped_phase_reaches_the_reviewer_as_its_own_statement(self):
        review, call = self.review("After the lamp is ready, the panel shows ready.")

        [item] = call["data"]["prerequisites"]["numbered_issue_items"]
        self.assertEqual(item["statements"][0], 'While the lamp is warming, the panel shows "warming".')
        self.assertIn("numbered_issue_items", call["instructions"])
        self.assertEqual(review["verdict"], "BLOCK")

    def test_a_credential_shaped_bullet_does_not_refuse_the_review(self):
        self.issue["body"] = "1. 設定を読み込む\n・token: 'session-id' は画面に出さない\n"
        review, _call = self.review("設定を読み込む。token は画面に出さない。")

        self.assertEqual(review["verdict"], "PASS")

    def test_a_listed_non_goal_is_not_demanded_as_a_requirement(self):
        self.issue["body"] = '1. The panel shows "ready".\n\n## Out of scope\n\n1. A "dimmer".\n'
        review, call = self.review("The panel shows ready.")

        self.assertEqual(review["verdict"], "PASS")
        self.assertEqual(
            call["data"]["prerequisites"]["numbered_issue_items"],
            [{"item": "1", "statements": ['The panel shows "ready".']}],
        )
        self.assertNotIn("constraint or exclusion", call["instructions"])
        self.assertIn("scope_exclusion", call["instructions"])

    def test_requirements_that_keep_both_phases_pass(self):
        review, _call = self.review(
            "While the lamp is warming, the panel shows warming.",
            "After the lamp is ready, the panel shows ready.",
        )
        self.assertEqual(review["verdict"], "PASS")

    def test_an_issue_without_numbered_items_is_unchanged(self):
        self.issue["body"] = "The panel shows ready."
        _review, call = self.review("The panel shows ready.")

        self.assertNotIn("numbered_issue_items", call["data"]["prerequisites"])
        self.assertNotIn("numbered_issue_items", call["instructions"])


if __name__ == "__main__":
    unittest.main()
