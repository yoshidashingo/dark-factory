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

from factory import cli, risk, workflow
from factory.sources import Repository
from factory.state import STAGES, StateError


_ISSUE = {
    "number": 7,
    "url": "https://github.com/example/project/issues/7",
    "state": "open",
    "repository": "example/project",
    "title": "Fixture issue",
    "body": "",
}
_IMAGE = "sha256:defc416e30ac8d460653bf04736f88ec608448d463a9bd1f75a1ecc1ee091b8c"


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
        return (
            {
                "verdict": self.verdict,
                "evidence": ["fixture"],
                "reason_code": self.reason_code,
                "feedback_ids": list(self.feedback_ids),
            },
            {"session_id": f"review-{stage}-{self.sequence}"},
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
            return (
                {
                    "verdict": "PASS",
                    "evidence": ["Every approved fixture requirement has a concrete criterion."],
                    "reason_code": "none",
                    "feedback_ids": [],
                },
                {"session_id": f"spec-reviewer-{len(self.calls)}"},
            )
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
    stage: str, factory: workflow.Factory, run_id: str, revision: str
) -> dict[str, Any]:
    if stage == "requirements":
        return _requirements()
    if stage == "spec":
        return _spec()
    if stage == "implement":
        edits = [{"path": "README.md", "content": "# Updated fixture\n"}]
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
                "path": "README.md",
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


class ReviewReasonContractTests(unittest.TestCase):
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
                repair_agent.inputs[0]["acceptance_criteria_budget"]["candidate_maximum"], 20
            )
            self.assertIn("retry_missing_requirement_ids", repair_agent.instructions[0])
            self.assertEqual(repair_agent.schemas[0]["properties"]["criteria"]["maxItems"], 20)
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
                    "total_maximum": 20,
                    "reserved_business_rule_criteria": 1,
                    "candidate_maximum": 19,
                },
            )
            self.assertEqual(agent.schemas[0]["properties"]["criteria"]["maxItems"], 19)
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
                        candidate_factory._scoped_source_context = (
                            lambda _run_id, _revision: [
                                {"path": "README.md", "content": "# Fixture\n"}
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


if __name__ == "__main__":
    unittest.main()
