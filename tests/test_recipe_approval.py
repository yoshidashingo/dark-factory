from __future__ import annotations

import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, issue_intake, risk, workflow
from factory.preview import normalize_recipe
from factory.sources import Repository
from factory.state import STAGES
from factory.workflow import Factory, WorkflowError
from test_lean import _lean_executable, _run_lean


ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
_HEX_DECISION = "decide (approved = current ∧ validRecipeDigest approved = true)"
_MUTANT_DECISION = "decide (validRecipeDigest approved = true ∧ current = current)"


def recipe(*, health_path="/ready", explicit_default=False):
    checks = [
        {
            "id": "static-source",
            "category": "static",
            "description": "Check source structure.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
        {
            "id": "heading-acceptance",
            "category": "acceptance",
            "description": "Check the public heading contract.",
            "argv": ["python3", "-I", "-c", "pass"],
            "acceptance_contract": {
                "path": "index.html",
                "expected_format": "HTML fragment with one heading",
                "properties": ["heading-visible"],
            },
            "regression_paths": ["index.html"],
        },
        {
            "id": "private-input-red-team",
            "category": "red_team",
            "description": "Check private inputs stay undisclosed.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
    ]
    if explicit_default:
        for check in checks:
            check["timeout_seconds"] = 30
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
        "health_path": health_path,
        "checks": checks,
    }


class _Agents:
    def __init__(self):
        self.calls = []
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        self.sequence += 1
        self.calls.append(
            {
                "stage": stage,
                "role": role,
                "instructions": instructions,
                "data": copy.deepcopy(data),
            }
        )
        metadata = {
            "session_id": f"recipe-approval-session-{self.sequence}",
            "requested_model": "codex-default",
            "requested_effort": "max",
        }
        if role == "reviewer":
            response = {
                "verdict": "PASS",
                "evidence": ["AC-001", "recipe-digest-binding"],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return (
                response,
                metadata,
            )
        if stage != "spec":
            raise AssertionError(f"Unexpected model call {stage}/{role}")
        check_ids = [item["id"] for item in data["configured_acceptance_checks"]]
        return (
            {
                "summary": "The criterion follows the configured public contract.",
                "criteria": [
                    {
                        "id": "AC-001",
                        "requirement_id": "REQ-001",
                        "given": "The pinned project has an output page.",
                        "when": "The output is reviewed against the recipe.",
                        "then": "The public heading contract is satisfied.",
                        "check_ids": check_ids,
                    }
                ],
                "lean": {
                    "decision": "not_applicable",
                    "property": "This model response does not add a state transition.",
                    "rationale": "Recipe approval is deterministically bound outside the model response.",
                    "scope": "The specification approval digest and preview preflight.",
                },
            },
            metadata,
        )


class _ApprovedIssueIntakeAgents:
    def respond(self, stage, role, _instructions, _data, _schema):
        if stage != "issue_triage":
            raise AssertionError(f"Unexpected intake call: {stage} {role}")
        if role == "worker":
            return (
                {
                    "decision": "adopt",
                    "rationale": "The synthetic recipe fixture is in scope.",
                    "reasons": ["synthetic fixture evidence"],
                    "dependencies": [],
                    "estimate_minutes": 10,
                    "reconsideration": "Revisit if the fixture changes.",
                },
                {"session_id": "recipe-approval-intake-worker"},
            )
        if role == "reviewer":
            return (
                {
                    "verdict": "PASS",
                    "decision": "adopt",
                    "rationale": "The independent synthetic review supports adoption.",
                },
                {"session_id": "recipe-approval-intake-reviewer"},
            )
        raise AssertionError(f"Unexpected intake role: {role}")


class RecipeApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        (self.root / "index.html").write_text("<h1>Original</h1>\n", encoding="utf-8")
        self.git("add", "index.html")
        self.git("commit", "-m", "initial fixture")
        self.repo = Repository(self.root)
        self.issue = {
            "number": 54,
            "title": "Bind spec approval to recipe",
            "body": "Synthetic local fixture.",
            "state": "OPEN",
            "url": "https://github.com/example/project/issues/54",
            "repository": "example/project",
        }
        self.requirements = {
            "summary": "Keep the heading output aligned with the accepted contract.",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "The public heading contract remains satisfied.",
                    "source": "issue",
                    "evidence_paths": ["index.html"],
                }
            ],
            "open_questions": [],
        }

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def factory_state(self):
        stages = {stage: {"status": "pending", "attempts": 0} for stage in STAGES}
        stages["requirements"]["artifact"] = copy.deepcopy(self.requirements)
        return {
            "run_id": "a" * 32,
            "revision": self.repo.revision,
            "issue": copy.deepcopy(self.issue),
            "issue_sha256": issue_intake.canonical_sha256(self.issue),
            "stages": stages,
            "reviews": {},
            "checks": {},
            "evidence": [],
        }

    def approved_spec(self, factory):
        state = self.factory_state()
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(factory.repo.state_dir),
            state["run_id"],
            state["issue"],
            _ApprovedIssueIntakeAgents(),
        )
        artifact = factory._spec(state, run_id=state["run_id"])
        review = factory._review("spec", artifact, state, state["run_id"])
        self.assertEqual(review["verdict"], "PASS")
        return artifact, review

    def preview_state(self, spec_artifact):
        graph = {"revision": self.repo.revision, "nodes": [], "edges": []}
        edits = [{"path": "index.html", "content": "<h1>Updated</h1>\n"}]
        spec_recipe_digest = spec_artifact.get("recipe_digest")
        recipe_digest = (
            spec_recipe_digest
            if isinstance(spec_recipe_digest, str)
            else workflow._canonical_digest(None)
        )
        graph_digest = workflow._canonical_digest(graph)
        edit_digest = workflow._canonical_digest(edits)
        change_risk = {
            "schema_version": risk.REPORT_SCHEMA_VERSION,
            "band": "medium",
            "reasons": ["business_logic_change"],
            "base_revision": self.repo.revision,
            "graph_digest": graph_digest,
            "edit_digest": edit_digest,
            "recipe_digest": recipe_digest,
            "changed_paths": ["index.html"],
            "affected_paths": ["index.html"],
            "omissions": [],
            "investigation": {
                "initial_reasons": [],
                "final_reasons": [],
                "reread_paths": [],
            },
        }
        self.assertTrue(
            risk.validate_change_risk(
                change_risk,
                base_revision=self.repo.revision,
                graph_digest=graph_digest,
                edit_digest=edit_digest,
                recipe_digest=recipe_digest,
                changed_paths=["index.html"],
            )
        )
        return {
            "run_id": "b" * 32,
            "revision": self.repo.revision,
            "issue": copy.deepcopy(self.issue),
            "issue_sha256": issue_intake.canonical_sha256(self.issue),
            "self_host_scope": None,
            "stages": {
                "graph": {
                    "status": "passed",
                    "artifact": graph,
                },
                "requirements": {
                    "status": "passed",
                    "artifact": copy.deepcopy(self.requirements),
                },
                "spec": {"status": "passed", "artifact": copy.deepcopy(spec_artifact)},
                "implement": {
                    "status": "passed",
                    "artifact": {
                        "base_revision": self.repo.revision,
                        "edits": edits,
                        "graph_digest": graph_digest,
                        "edit_digest": edit_digest,
                        "recipe_digest": recipe_digest,
                        "change_risk": change_risk,
                    },
                },
                "preview": {"status": "pending", "attempts": 0},
            },
        }

    def assert_preview_effects_not_reached(self, factory, state):
        with (
            patch.object(workflow.branch, "validate_edits") as validate_edits,
            patch.object(workflow.branch, "create_review_branch") as create_branch,
            patch.object(workflow.branch, "export_snapshot") as export_snapshot,
            patch.object(workflow.preview, "deployment") as deployment,
        ):
            with self.assertRaisesRegex(WorkflowError, "Passed stages are immutable.*Start a new run"):
                factory._preview(state["run_id"], state)
        validate_edits.assert_not_called()
        create_branch.assert_not_called()
        export_snapshot.assert_not_called()
        deployment.assert_not_called()

    def test_spec_binds_normalized_recipe_and_reviewer_sees_operator_digest(self):
        configured = recipe()
        factory = Factory(self.repo, _Agents(), configured)
        artifact, review = self.approved_spec(factory)
        expected = normalize_recipe(configured)
        self.assertEqual(artifact["recipe_digest"], workflow._canonical_digest(expected))
        self.assertEqual(artifact["acceptance_mapping_status"], "evaluated")
        self.assertEqual(artifact["configured_acceptance_check_ids"], ["heading-acceptance"])
        self.assertEqual(
            artifact["acceptance_plan_sha256"],
            workflow.spec_acceptance_plan_digest(artifact, self.requirements),
        )
        reviewer_call = next(
            call for call in factory.agents.calls
            if call["stage"] == "spec" and call["role"] == "reviewer"
        )
        self.assertEqual(reviewer_call["data"]["artifact"]["recipe_digest"], factory.recipe_digest)
        self.assertEqual(
            reviewer_call["data"]["artifact"]["acceptance_plan_sha256"],
            artifact["acceptance_plan_sha256"],
        )
        prerequisites = reviewer_call["data"]["prerequisites"]
        self.assertEqual(prerequisites["recipe_digest"], factory.recipe_digest)
        self.assertEqual(prerequisites["acceptance_mapping_status"], "evaluated")
        self.assertEqual(review["verdict"], "PASS")

    def test_plan_digest_recomputes_for_legacy_spec_and_rejects_stale_or_changed_inputs(self):
        factory = Factory(self.repo, _Agents(), recipe())
        approved, _review = self.approved_spec(factory)
        expected = workflow.spec_acceptance_plan_digest(approved, self.requirements)
        state = self.factory_state()
        state["stages"]["spec"] = {
            "status": "passed",
            "artifact": copy.deepcopy(approved),
        }

        legacy_spec = state["stages"]["spec"]["artifact"]
        legacy_spec.pop("acceptance_plan_sha256")
        self.assertEqual(
            workflow._validated_acceptance_plan_digest(state, factory.recipe), expected
        )

        legacy_spec["acceptance_plan_sha256"] = "f" * 64
        with self.assertRaisesRegex(WorkflowError, "acceptance plan digest is stale"):
            workflow._validated_acceptance_plan_digest(state, factory.recipe)
        legacy_spec.pop("acceptance_plan_sha256")

        changed_recipe = recipe()
        changed_recipe["checks"][1]["acceptance_contract"]["expected_format"] = (
            "JSON object with a heading"
        )
        with self.assertRaisesRegex(WorkflowError, "differs from the approved specification"):
            workflow._validated_acceptance_plan_digest(state, changed_recipe)

        malformed_spec = copy.deepcopy(legacy_spec)
        malformed_spec["criteria"][0]["check_ids"] = ["not-configured"]
        state["stages"]["spec"]["artifact"] = malformed_spec
        with self.assertRaisesRegex(WorkflowError, "acceptance plan is invalid"):
            workflow._validated_acceptance_plan_digest(state, factory.recipe)

    def test_spec_uses_current_normalized_contract_when_recipe_changes_before_approval(self):
        factory = Factory(self.repo, _Agents(), recipe())
        factory.recipe["checks"][1]["acceptance_contract"]["expected_format"] = (
            "HTML document with a visible heading"
        )
        artifact, _review = self.approved_spec(factory)
        self.assertEqual(artifact["recipe_digest"], workflow._canonical_digest(factory.recipe))
        reviewer_call = next(
            call for call in factory.agents.calls
            if call["stage"] == "spec" and call["role"] == "reviewer"
        )
        contract = reviewer_call["data"]["prerequisites"]["configured_acceptance_checks"][0][
            "acceptance_contract"
        ]
        self.assertEqual(contract["expected_format"], "HTML document with a visible heading")

    def test_explicit_default_reopens_and_passes_digest_gate_before_branch_creation(self):
        original = Factory(self.repo, _Agents(), recipe())
        approved, _ = self.approved_spec(original)
        resumed = Factory(self.repo, _Agents(), recipe(explicit_default=True))
        self.assertEqual(original.recipe, resumed.recipe)
        self.assertEqual(original.recipe_digest, resumed.recipe_digest)
        state = self.preview_state(approved)
        omitted_recipe_caller = Factory(self.repo, _Agents(), None)
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(omitted_recipe_caller.repo.state_dir),
            state["run_id"],
            state["issue"],
            _ApprovedIssueIntakeAgents(),
        )
        with self.assertRaisesRegex(WorkflowError, "recipe bound to the approved specification"):
            omitted_recipe_caller._implement(state, state["run_id"])
        self.assertEqual(omitted_recipe_caller.agents.calls, [])
        edits = state["stages"]["implement"]["artifact"]["edits"]
        original.recipe["checks"][0]["timeout_seconds"] = 30
        with (
            patch.object(workflow.branch, "validate_edits", return_value=edits) as equivalent_validate,
            patch.object(workflow.branch, "create_review_branch", side_effect=RuntimeError("branch sentinel")) as equivalent_branch,
        ):
            with self.assertRaisesRegex(RuntimeError, "branch sentinel"):
                original._preview(state["run_id"], state)
        equivalent_validate.assert_called_once()
        equivalent_branch.assert_called_once()
        with (
            patch.object(workflow.branch, "validate_edits", return_value=edits) as validate_edits,
            patch.object(workflow.branch, "create_review_branch", side_effect=RuntimeError("branch sentinel")) as create_branch,
            patch.object(workflow.branch, "export_snapshot") as export_snapshot,
            patch.object(workflow.preview, "deployment") as deployment,
        ):
            with self.assertRaisesRegex(RuntimeError, "branch sentinel"):
                resumed._preview(state["run_id"], state)
        validate_edits.assert_called_once()
        create_branch.assert_called_once()
        export_snapshot.assert_not_called()
        deployment.assert_not_called()

    def test_in_place_recipe_mutation_after_approval_blocks_preview_and_implement(self):
        factory = Factory(self.repo, _Agents(), recipe())
        approved, _ = self.approved_spec(factory)
        state = self.preview_state(approved)
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(factory.repo.state_dir),
            state["run_id"],
            state["issue"],
            _ApprovedIssueIntakeAgents(),
        )
        factory.recipe["health_path"] = "/changed-after-approval"
        calls_before = len(factory.agents.calls)
        with self.assertRaisesRegex(WorkflowError, "Passed stages are immutable.*Start a new run"):
            factory._implement(state, state["run_id"])
        self.assertEqual(len(factory.agents.calls), calls_before)
        self.assert_preview_effects_not_reached(factory, state)

    def test_same_ids_with_changed_meaning_command_or_config_stop_before_effects(self):
        original = Factory(self.repo, _Agents(), recipe())
        approved, _ = self.approved_spec(original)
        mutations = (
            lambda value: value["checks"][1]["acceptance_contract"].update(
                expected_format="JSON document with a heading field"
            ),
            lambda value: value["checks"][1]["argv"].__setitem__(3, "pass # changed command"),
            lambda value: value.update(health_path="/healthz"),
        )
        for mutate in mutations:
            current_recipe = copy.deepcopy(recipe())
            mutate(current_recipe)
            resumed = Factory(self.repo, _Agents(), current_recipe)
            self.assertNotEqual(resumed.recipe_digest, approved["recipe_digest"])
            self.assertEqual(
                [item["id"] for item in resumed.recipe["checks"]],
                [item["id"] for item in original.recipe["checks"]],
            )
            self.assert_preview_effects_not_reached(resumed, self.preview_state(approved))

    def test_recipe_less_spec_is_unevaluated_late_recipe_blocks_and_fresh_review_passes(self):
        recipe_less = Factory(self.repo, _Agents(), None)
        unevaluated, _ = self.approved_spec(recipe_less)
        self.assertIsNone(unevaluated["recipe_digest"])
        self.assertEqual(unevaluated["acceptance_mapping_status"], "unevaluated")
        self.assertEqual(unevaluated["configured_acceptance_check_ids"], [])
        self.assertEqual(unevaluated["criteria"][0]["check_ids"], [])

        configured = Factory(self.repo, _Agents(), recipe())
        state = self.preview_state(unevaluated)
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(configured.repo.state_dir),
            state["run_id"],
            state["issue"],
            _ApprovedIssueIntakeAgents(),
        )
        self.assert_preview_effects_not_reached(configured, state)
        with self.assertRaisesRegex(WorkflowError, "acceptance mapping is unevaluated"):
            configured._implement(state, state["run_id"])
        self.assertEqual(configured.agents.calls, [])

        status_run_id = recipe_less.new_run()
        implement_pending = self.status_state(unevaluated, run_id=status_run_id)
        with patch.object(recipe_less.store, "load_status", return_value=implement_pending):
            pending_safe = cli._safe_status(recipe_less.status(status_run_id))
        self.assertEqual(pending_safe["stop_gate"]["reason"], "stage_pending")

        status_state = self.status_state(unevaluated, run_id=status_run_id)
        status_state["stages"]["implement"]["status"] = "passed"
        with (
            patch.object(recipe_less.store, "load_status", return_value=status_state),
            patch.object(recipe_less.store, "risk_approval_status", return_value="not_required"),
        ):
            raw = recipe_less.status(status_run_id)
            self.assertEqual(
                raw["stop_gate"]["reason"], workflow.SPEC_RECIPE_APPROVAL_STOP_REASON
            )
            safe = cli._safe_status(raw)
        self.assertEqual(safe["stop_gate"]["reason"], "fresh_spec_approval_required")
        self.assertIn("Passed stages are immutable", safe["stop_gate"]["recovery"])
        self.assertIn("Start a new run", safe["stop_gate"]["recovery"])

        fresh = Factory(self.repo, _Agents(), recipe())
        fresh_spec, fresh_review = self.approved_spec(fresh)
        self.assertEqual(fresh_review["verdict"], "PASS")
        self.assertEqual(fresh_spec["recipe_digest"], fresh.recipe_digest)
        self.assertEqual(fresh_spec["acceptance_mapping_status"], "evaluated")

        no_recipe = Factory(self.repo, _Agents(), None)
        evaluated_run_id = no_recipe.new_run()
        evaluated_state = self.status_state(fresh_spec, run_id=evaluated_run_id)
        evaluated_state["stages"]["implement"]["status"] = "passed"
        with (
            patch.object(no_recipe.store, "load_status", return_value=evaluated_state),
            patch.object(no_recipe.store, "risk_approval_status", return_value="not_required"),
        ):
            evaluated_safe = cli._safe_status(no_recipe.status(evaluated_run_id))
        self.assertEqual(evaluated_safe["stop_gate"]["reason"], "recipe_required")

        fresh_state = self.preview_state(fresh_spec)
        edits = fresh_state["stages"]["implement"]["artifact"]["edits"]
        with (
            patch.object(workflow.branch, "validate_edits", return_value=edits) as validate_edits,
            patch.object(workflow.branch, "create_review_branch", side_effect=RuntimeError("branch sentinel")) as create_branch,
        ):
            with self.assertRaisesRegex(RuntimeError, "branch sentinel"):
                fresh._preview(fresh_state["run_id"], fresh_state)
        validate_edits.assert_called_once()
        create_branch.assert_called_once()

    def test_unevaluated_recipe_status_waits_for_prior_operator_approval(self):
        recipe_less = Factory(self.repo, _Agents(), None)
        unevaluated, _review = self.approved_spec(recipe_less)
        run_id = recipe_less.new_run()
        state = self.status_state(unevaluated, run_id=run_id)
        state["stages"]["implement"]["status"] = "passed"
        state["approval_requirements"] = ["implement"]
        expected = copy.deepcopy(state)
        with (
            patch.object(recipe_less.store, "load_status", return_value=state),
            patch.object(recipe_less.store, "risk_approval_status", return_value="not_required"),
        ):
            pending = cli._safe_status(recipe_less.status(run_id))
        self.assertEqual(pending["stages"]["implement"]["operator_approval"]["status"], "pending")
        self.assertEqual(pending["stop_gate"]["reason"], "operator_approval_required")
        self.assertEqual(state, expected)

        implement = state["stages"]["implement"]
        implement["artifact_sha256"] = "a" * 64
        implement["review_sha256"] = "b" * 64
        implement["prerequisites"] = {}
        state["operator_approvals"] = {
            "implement": {
                "stage": "implement",
                "artifact_sha256": implement["artifact_sha256"],
                "review_sha256": implement["review_sha256"],
                "prerequisites": {},
                "approved_at_ms": 1,
            }
        }
        expected = copy.deepcopy(state)
        with (
            patch.object(recipe_less.store, "load_status", return_value=state),
            patch.object(recipe_less.store, "risk_approval_status", return_value="not_required"),
        ):
            resolved = cli._safe_status(recipe_less.status(run_id))
        self.assertEqual(resolved["stages"]["implement"]["operator_approval"]["status"], "approved")
        self.assertEqual(resolved["stop_gate"]["reason"], "fresh_spec_approval_required")
        self.assertEqual(state, expected)

    def test_completed_legacy_status_remains_readable_without_recipe_binding(self):
        factory = Factory(self.repo, _Agents(), recipe())
        run_id = factory.new_run()
        legacy_spec = {
            "summary": "Legacy approved specification",
            "criteria": [{"id": "AC-001", "check_ids": []}],
            "lean": {"decision": "not_applicable"},
        }
        state = self.status_state(legacy_spec, completed=True, run_id=run_id)
        with patch.object(factory.store, "load_status", return_value=state):
            raw = factory.status(run_id)
        safe = cli._safe_status(raw)
        self.assertIsNone(safe["stop_gate"])
        self.assertEqual(safe["stages"]["spec"]["status"], "passed")
        self.assertEqual(safe["stages"]["preview"]["status"], "passed")
        self.assertEqual(safe["preview"]["health_status"], "healthy")
        self.assertEqual(safe["acceptance_mapping"]["status"], "unavailable")
        self.assertEqual(safe["acceptance_mapping"]["approval"], "approved")

    def test_optional_recipe_status_read_preserves_a_stored_block_review(self):
        configured = Factory(self.repo, _Agents(), recipe())
        bound_spec, _ = self.approved_spec(configured)
        no_recipe_factory = Factory(self.repo, _Agents(), None)
        run_id = no_recipe_factory.new_run()
        state = self.status_state(bound_spec, run_id=run_id)
        state["stages"]["implement"]["status"] = "blocked"
        state["stages"]["implement"]["attempts"] = 1
        state["reviews"]["implement"] = {
            "verdict": "BLOCK",
            "session_id": "stored-block-review",
            "reason_code": "requirement_mismatch",
            "feedback_ids": ["REQ-001"],
        }
        with patch.object(no_recipe_factory.store, "load_status", return_value=state):
            safe = cli._safe_status(no_recipe_factory.status(run_id))
        self.assertEqual(safe["stop_gate"]["reason"], "review_blocked")
        self.assertEqual(
            safe["stages"]["implement"]["review"]["reason_code"],
            "requirement_mismatch",
        )
        self.assertNotIn("recovery", safe["stop_gate"])

    def status_state(self, spec_artifact, *, completed=False, run_id="d" * 32):
        preview_passed = completed
        stages = {}
        for stage in STAGES:
            passed = completed or stage in {"analyze", "graph", "requirements", "spec"}
            stages[stage] = {
                "status": "passed" if passed else "pending",
                "attempts": 1 if passed else 0,
            }
        stages["requirements"]["artifact"] = copy.deepcopy(self.requirements)
        stages["spec"]["artifact"] = copy.deepcopy(spec_artifact)
        stages["spec"]["artifact_sha256"] = workflow._canonical_digest(spec_artifact)
        if preview_passed:
            stages["preview"]["artifact"] = {
                "branch": f"factory/{run_id}",
                "commit": "e" * 40,
                "recipe_digest": "f" * 64,
                "snapshot_digest": "a" * 64,
                "health": {"status": "healthy"},
            }
        return {
            "run_id": run_id,
            "revision": "b" * 40,
            "issue": copy.deepcopy(self.issue),
            "stages": stages,
            "reviews": {},
            "checks": {},
        }


class RecipeApprovalLeanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lean = _lean_executable()
        if cls.lean is None:
            raise unittest.SkipTest("Lean is not installed; set FACTORY_LEAN to opt in to proof tests")
        version = subprocess.run(
            [cls.lean, "--version"], capture_output=True, text=True, check=True
        ).stdout
        if "Lean (version 4.31.0," not in version:
            raise RuntimeError(f"expected pinned Lean 4.31.0, got: {version.strip()}")

    def test_digest_binding_proof_and_changed_digest_mutant(self):
        source = (FORMAL / "RecipeApproval.lean").read_text(encoding="utf-8")
        self.assertEqual(source.count(_HEX_DECISION), 1)
        with tempfile.TemporaryDirectory(prefix="dark-factory-recipe-approval-lean-") as temporary:
            root = Path(temporary)
            original_dir = root / "original"
            mutant_dir = root / "mutant"
            original_dir.mkdir()
            mutant_dir.mkdir()

            original_source = original_dir / "RecipeApproval.lean"
            original_source.write_text(source, encoding="utf-8")
            proof = _run_lean(
                self.lean,
                original_dir,
                original_source,
                output=original_dir / "RecipeApproval.olean",
            )
            self.assertEqual(proof.returncode, 0, proof.stdout + proof.stderr)
            self.assertIn("depends on axioms: [propext]", proof.stdout)
            self.assertNotIn("sorryAx", proof.stdout)

            mutant_source = source.replace(_HEX_DECISION, _MUTANT_DECISION, 1)
            self.assertNotEqual(mutant_source, source)
            theorem_start = mutant_source.index("\ntheorem preview_requires_same_valid_digest")
            mutant_model = mutant_dir / "RecipeApproval.lean"
            mutant_model.write_text(mutant_source[:theorem_start] + "\n", encoding="utf-8")
            model = _run_lean(
                self.lean,
                mutant_dir,
                mutant_model,
                output=mutant_dir / "RecipeApproval.olean",
            )
            self.assertEqual(model.returncode, 0, model.stdout + model.stderr)

            witness = mutant_dir / "MutantWitness.lean"
            witness.write_text(
                "import RecipeApproval\n\n"
                "def oldDigest : RecipeDigest := 0\n"
                "def newDigest : RecipeDigest := 1\n"
                "theorem mutant_accepts_changed_digest :\n"
                "    previewAllowed (some oldDigest) (some newDigest) = true := by\n"
                "  rfl\n"
                "#print axioms mutant_accepts_changed_digest\n",
                encoding="utf-8",
            )
            counterexample = _run_lean(
                self.lean,
                mutant_dir,
                witness,
                output=mutant_dir / "MutantWitness.olean",
            )
            self.assertEqual(
                counterexample.returncode,
                0,
                counterexample.stdout + counterexample.stderr,
            )
            self.assertIn("mutant_accepts_changed_digest", counterexample.stdout)
            self.assertNotIn("sorryAx", counterexample.stdout)

            mutant_proof = mutant_dir / "MutantProof.lean"
            mutant_proof.write_text(mutant_source, encoding="utf-8")
            rejected = _run_lean(
                self.lean,
                mutant_dir,
                mutant_proof,
                output=mutant_dir / "MutantProof.olean",
            )
            diagnostic = rejected.stdout + rejected.stderr
            self.assertNotEqual(rejected.returncode, 0, diagnostic)
            self.assertIn("preview_requires_same_valid_digest", diagnostic)


if __name__ == "__main__":
    unittest.main()
