"""Stage-specific review reason contract tests."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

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
    def __init__(self, verdict: str, reason_code: str):
        self.verdict = verdict
        self.reason_code = reason_code
        self.calls: list[tuple[str, str]] = []
        self.instructions: dict[str, str] = {}
        self.schemas: dict[str, dict[str, Any]] = {}

    def respond(self, stage: str, role: str, instructions: str, _data: Any, schema: dict[str, Any]):
        self.calls.append((stage, role))
        self.instructions[stage] = instructions
        self.schemas[stage] = schema
        return (
            {
                "verdict": self.verdict,
                "evidence": ["fixture"],
                "reason_code": self.reason_code,
                "feedback_ids": [],
            },
            {"session_id": "review-" + stage},
        )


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
        return {
            "branch": "factory/" + run_id,
            "revision": revision,
            "commit": revision,
            "tree": revision,
            "recipe": factory.recipe,
            "recipe_digest": factory.recipe_digest,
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
    ):
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.store.run_stage(
                run_id,
                stage,
                lambda _state: artifact,
                lambda item, state: factory._review(stage, item, state, run_id),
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
