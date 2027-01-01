"""Runtime integration tests for operator-approved typed business rules."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents as agent_adapter
from factory import branch, business_rules, delivery, knowledge, preview, sources, workflow
from factory.sources import Repository
from factory.state import STAGES
from factory.workflow import Factory, WorkflowError
from test_branch import isolate_git_environment


_ISSUE = {
    "repository": "example/rules",
    "number": 12,
    "title": "Keep one refund within the approved limit",
    "body": "A single refund at the maximum approved amount is accepted.",
    "state": "OPEN",
    "url": "https://github.com/example/rules/issues/12",
}


def _observer_script() -> str:
    return (
        "import importlib.util,json,sys; "
        "raw=sys.stdin.read(); sys.exit(0) if not raw.strip() else None; "
        "spec=importlib.util.spec_from_file_location('candidate','business.py'); "
        "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
        "data=json.loads(raw); "
        "rows=[(case,module.refund(case['amount_minor'],5,case['initial_ledger'])) "
        "for case in data['cases']]; "
        "print(json.dumps({'schema_version':1,'cases':["
        "{'case_id':case['case_id'],'accepted':result[0],'ledger':result[1],"
        "'total_minor':result[2]} for case,result in rows]},separators=(',',':')) )"
    )


def _recipe() -> dict[str, object]:
    return {
        "version": 1,
        "image": "python:3.12-slim",
        "argv": ["python3", "-I", "-c", "import http.server; http.server.HTTPServer(('0.0.0.0',8765),http.server.SimpleHTTPRequestHandler).serve_forever()"],
        "port": 8765,
        "health_path": "/",
        "checks": [
            {
                "id": "static-present",
                "category": "static",
                "description": "Check the policy and refund module are available.",
                "argv": ["python3", "-I", "-c", "from pathlib import Path; assert Path('/workspace/business.py').is_file()"],
            },
            {
                "id": "refund-observer",
                "category": "acceptance",
                "description": "Run the frozen refund observer over structured cases.",
                "argv": ["python3", "-I", "-c", _observer_script()],
                "regression_paths": ["business.py"],
            },
            {
                "id": "red-team-clean",
                "category": "red_team",
                "description": "Check that the candidate has no unexpected executable entry point.",
                "argv": ["python3", "-I", "-c", "from pathlib import Path; assert Path('/workspace/business.py').is_file()"],
            },
        ],
    }


class _Worker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object], dict[str, object], str, str]] = []
        self._sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        self._sequence += 1
        self.calls.append((stage, data, schema, instructions, role))
        metadata = {"session_id": f"business-workflow-{self._sequence:04d}-{stage}-{role}"}
        if stage == "issue_triage":
            if role == "worker":
                return (
                    {
                        "decision": "adopt",
                        "rationale": "The fixture issue has a bounded, testable refund rule.",
                        "reasons": ["The accepted amount and resulting state can be checked."],
                        "dependencies": [],
                        "estimate_minutes": 30,
                        "reconsideration": "Revisit if the approved scope changes.",
                    },
                    metadata,
                )
            if role == "reviewer":
                return (
                    {
                        "verdict": "PASS",
                        "decision": "adopt",
                        "rationale": "The bounded issue decision is supported by the fixture.",
                    },
                    metadata,
                )
        if role == "reviewer":
            if stage == "requirements" and "question_review_required" in data:
                return (
                    {
                        "verdict": "PASS",
                        "materiality": "not_applicable",
                        "necessity_after_evidence": "not_applicable",
                        "evidence_accuracy": "not_applicable",
                        "conflict_accuracy": "not_applicable",
                        "recommendation": "not_applicable",
                        "typed_rule_consistency": "consistent",
                        "evidence": ["Every candidate field preserves the typed refund limit."],
                    },
                    metadata,
                )
            response = {
                "verdict": "PASS",
                "evidence": ["Reviewed the pinned artifact and deterministic checks."],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return response, metadata
        if role != "worker":
            raise AssertionError(f"Unexpected role: {role}")
        if stage == "requirements":
            return (
                {
                    "summary": "Enforce one refund against its reviewed integer limit.",
                    # Ordinary requirements use IDs outside the typed rule reservation.
                    "requirements": [{
                        "id": "REQ-001",
                        "text": "Keep the refund operation bounded.",
                        "source": "repository",
                        "evidence_paths": ["business.py"],
                    }],
                    "open_questions": [],
                    "assumptions": [],
                    "clarification_resolutions": [],
                    "unverified_statements": [],
                },
                metadata,
            )
        if stage == "spec":
            return (
                {
                    "summary": "The refund limit is enforced and its resulting ledger is consistent.",
                    # The runtime must add the rule criterion even if the model
                    # response fails to include it.
                    "criteria": [{
                        "id": "AC-990",
                        "requirement_id": "REQ-001",
                        "given": "One refund is submitted.",
                        "when": "The refund is evaluated.",
                        "then": "The result is consistent with its configured check.",
                        "check_ids": ["refund-observer"],
                    }],
                    "lean": {
                        "decision": "not_applicable",
                        "property": "The fixture checks a single bounded integer event.",
                        "rationale": "The independent host comparison covers the finite boundaries.",
                        "scope": "One refund event and its ledger state.",
                    },
                },
                metadata,
            )
        if stage == "implement":
            return (
                {
                    "summary": "Document the single refund boundary operation.",
                    "edits": [{
                        "path": "business.py",
                        "content": (
                            '"""Single-event refund operation used by the approved rule."""\n'
                            "def refund(amount_minor, limit_minor, initial_ledger):\n"
                            "    accepted = type(amount_minor) is int and 0 <= amount_minor <= limit_minor\n"
                            "    ledger = initial_ledger + [amount_minor] if accepted else initial_ledger\n"
                            "    return accepted, ledger, sum(ledger)\n"
                        ),
                    }],
                },
                metadata,
            )
        raise AssertionError(f"Unexpected worker stage: {stage}")


class _LocalRecipeDeployment:
    """Execute the approved observer argv against a real candidate file fixture."""

    def __init__(self, root: Path, recipe: dict[str, object]) -> None:
        self.root = root
        self.recipe = preview.normalize_recipe(recipe)
        self.image_id = "sha256:" + "a" * 64
        self.recipe["image"] = self.image_id

    def run_business_rule_observer(self, check_id, cases):
        check = next(item for item in self.recipe["checks"] if item["id"] == check_id)
        payload = {
            "schema_version": 1,
            "cases": [
                dict(
                    case,
                    initial_ledger=[1] if case.get("case_id") in {
                        "limit_plus_one_seeded", "negative_one_seeded",
                    } else [],
                )
                for case in cases
            ],
        }
        completed = subprocess.run(
            check["argv"],
            cwd=self.root,
            input=json.dumps(payload),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
            check=False,
        )
        return {
            "returncode": completed.returncode,
            "timed_out": False,
            "stdout_truncated": False,
            "stdout": completed.stdout,
        }


class BusinessWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        temporary_root = Path(self.temporary.name)
        template = isolate_git_environment(self, temporary_root)
        self.root = temporary_root / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "--local", "core.hooksPath", str(template))
        self.git("config", "user.email", "business-workflow@example.invalid")
        self.git("config", "user.name", "Business Workflow Fixture")
        self.git("remote", "add", "origin", "https://github.com/example/rules.git")
        self.write("policy.md", "Refunds up to five minor units may be accepted.\n")
        self.write(
            "business.py",
            "def refund(amount_minor, limit_minor, initial_ledger):\n"
            "    accepted = type(amount_minor) is int and 0 <= amount_minor <= limit_minor\n"
            "    ledger = initial_ledger + [amount_minor] if accepted else initial_ledger\n"
            "    return accepted, ledger, sum(ledger)\n",
        )
        self.write("server.py", "pass\n")
        self.write("check.py", "pass\n")
        self.git("add", "--", "policy.md", "business.py", "server.py", "check.py")
        self.git("commit", "-m", "create refund fixture")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.fact = knowledge.add_fact(
            self.repo,
            system="payments.refunds",
            revision=self.revision,
            path="policy.md",
            start_line=1,
            end_line=1,
            text="Refunds up to five minor units may be accepted.",
            reviewer="fact-reviewer",
            approved=True,
        )
        self.rule = knowledge.add_rule(
            self.repo,
            system="payments.refunds",
            fact_id=self.fact["id"],
            text="Accept one refund when amount_minor is at most the reviewed limit.",
            reviewer="rule-reviewer",
            approved=True,
        )
        self.recipe = _recipe()
        self.binding = business_rules.add(
            self.repo,
            issue=_ISSUE,
            system="payments.refunds",
            revision=self.revision,
            rule_id=self.rule["id"],
            dependency_paths=["business.py", "check.py"],
            predicate={
                "op": "le",
                "metric": "amount_minor",
                "event_model": "single_refund",
                "limit_minor": 5,
                "min_minor": 0,
                "max_minor": 10,
                "currency": "USD",
            },
            recipe=self.recipe,
            check_id="refund-observer",
            reviewer="operator-reviewer",
            approved=True,
        )
        self.agent = _Worker()
        self.factory = Factory(self.repo, self.agent, recipe=self.recipe)
        self.state = {
            "run_id": "a" * 32,
            "revision": self.revision,
            "issue_sha256": workflow.issue_intake.canonical_sha256(_ISSUE),
            "issue": dict(_ISSUE),
            "stages": {
                "analyze": {
                    "status": "passed",
                    "artifact_sha256": workflow._canonical_digest(self.analysis),
                    "artifact": self.analysis,
                },
                "graph": {
                    "status": "passed",
                    "artifact_sha256": workflow._canonical_digest(self.graph),
                    "artifact": self.graph,
                },
                "requirements": {"status": "passed", "artifact": {}},
                "spec": {"artifact": {}},
                "implement": {"artifact": {}},
                "preview": {"artifact": {}},
                "verify": {"artifact": {}},
            },
        }

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            text=True,
        )
        return result.stdout.strip()

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def synthetic_issue_binding(self, issue: dict[str, object]) -> dict[str, object]:
        intake = {"intake_input_sha256": "c" * 64}
        return {
            "decision_id": "d" * 32,
            "issue_sha256": workflow.issue_intake.canonical_sha256(issue),
            "input_sha256": intake["intake_input_sha256"],
            "intake_context": intake,
            "issue_context": workflow._issue_context(issue),
        }

    def make_requirements_and_spec(self):
        binding = self.synthetic_issue_binding(self.state["issue"])
        with patch.object(Factory, "_approved_issue_binding", return_value=binding):
            requirements = self.factory._requirements(self.state, self.state["run_id"])
        self.state["stages"]["requirements"]["artifact"] = requirements
        with patch.object(Factory, "_approved_issue_binding", return_value=binding):
            spec = self.factory._spec(self.state, run_id=self.state["run_id"])
        self.state["stages"]["spec"]["artifact"] = spec
        return requirements, spec

    def test_live_binding_creates_reserved_requirement_and_acceptance_criterion(self) -> None:
        requirements, spec = self.make_requirements_and_spec()
        bundle = requirements["business_rule_bundle"]
        public_json = json.dumps(bundle)
        self.assertEqual([item["id"] for item in requirements["requirements"]], ["REQ-001", "REQ-990"])
        self.assertEqual(requirements["requirements"][-1]["evidence_paths"], ["policy.md"])
        self.assertEqual(len(bundle["plans"]), 1)
        self.assertEqual(bundle["plans"][0]["binding"]["rule_id"], self.rule["id"])
        self.assertEqual(bundle["plans"][0]["binding"]["fact_id"], self.fact["id"])
        self.assertRegex(bundle["plans"][0]["expectation_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(bundle["plans"][0]["acceptance"]["check_id"], "refund-observer")
        self.assertNotIn("expected", public_json)
        self.assertNotIn("ledger", public_json)
        self.assertEqual(
            [item["id"] for item in spec["criteria"]],
            ["AC-001", "AC-990"],
        )
        reserved_criterion = spec["criteria"][-1]
        self.assertEqual(reserved_criterion["requirement_id"], "REQ-990")
        self.assertEqual(reserved_criterion["check_ids"], ["refund-observer"])
        requirement_check = next(
            item for item in self.factory._stage_checks("requirements", requirements, self.state)
            if item["id"] == "business_rule_requirement_coverage"
        )
        spec_check = next(
            item for item in self.factory._stage_checks("spec", spec, self.state)
            if item["id"] == "business_rule_spec_coverage"
        )
        self.assertTrue(requirement_check["passed"])
        self.assertTrue(spec_check["passed"])
        self.assertIn("business_rule_plans", self.agent.calls[0][1])
        self.assertIn("typed_business_rules", self.agent.calls[1][1])

        worker_schemas = {
            stage: schema
            for stage, _data, schema, _instructions, role in self.agent.calls
            if role == "worker"
        }
        requirements_schema = worker_schemas["requirements"]
        spec_schema = worker_schemas["spec"]
        self.assertLess(
            requirements_schema["properties"]["requirements"]["maxItems"],
            workflow._REQUIREMENTS_SCHEMA["properties"]["requirements"]["maxItems"],
        )
        self.assertLess(
            spec_schema["properties"]["criteria"]["maxItems"],
            workflow._SPEC_SCHEMA["properties"]["criteria"]["maxItems"],
        )
        for schema in (requirements_schema, spec_schema):
            agent_adapter._check_provider_schema(schema)

    def test_declared_scope_and_business_sources_reach_worker_and_reviewer_in_same_order(self) -> None:
        issue = {
            **_ISSUE,
            "number": 13,
            "url": "https://github.com/example/rules/issues/13",
            "body": "Review `server*.py` for the refund boundary.",
        }
        business_rules.add(
            self.repo,
            issue=issue,
            system="payments.refunds",
            revision=self.revision,
            rule_id=self.rule["id"],
            dependency_paths=["business.py", "check.py"],
            predicate={
                "op": "le", "metric": "amount_minor", "event_model": "single_refund",
                "limit_minor": 5, "min_minor": 0, "max_minor": 10, "currency": "USD",
            },
            recipe=self.recipe,
            check_id="refund-observer",
            reviewer="operator-reviewer",
            approved=True,
        )
        fixture = Path(self.temporary.name) / "scoped-issue.json"
        fixture.write_text(json.dumps(issue), encoding="utf-8")
        run_id = self.factory.new_run()
        self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "graph")
        self.factory.bind_issue(run_id, "example/rules#13", fixture)
        self.assertEqual(self.factory.triage_issue_intake(run_id)["decision"], "adopt")
        self.factory.run_stage(run_id, "requirements")
        calls = [
            (data, role) for stage, data, _schema, _instructions, role in self.agent.calls
            if stage == "requirements"
        ]
        worker = next(data for data, role in calls if role == "worker")
        reviewer = next(data for data, role in calls if role == "reviewer" and "prerequisites" in data)
        worker_files = worker["source_files"]
        reviewer_files = reviewer["prerequisites"]["pinned_source_files"]
        self.assertEqual(worker_files, reviewer_files)
        self.assertEqual([item["path"] for item in worker_files],
                         ["business.py", "check.py", "policy.md", "server.py"])
        self.assertTrue(all(isinstance(item["content"], str) for item in worker_files))

    def test_missing_requirement_or_miswired_rule_criterion_fails_coverage(self) -> None:
        requirements, spec = self.make_requirements_and_spec()
        missing_requirement = {
            **requirements,
            "requirements": [item for item in requirements["requirements"] if item["id"] != "REQ-990"],
        }
        missing_check = next(
            item for item in self.factory._stage_checks("requirements", missing_requirement, self.state)
            if item["id"] == "business_rule_requirement_coverage"
        )
        self.assertFalse(missing_check["passed"])

        wrong_criterion = {
            **spec,
            "criteria": [
                {**item, "check_ids": ["static-present"]} if item["id"] == "AC-990" else item
                for item in spec["criteria"]
            ],
        }
        wrong_check = next(
            item for item in self.factory._stage_checks("spec", wrong_criterion, self.state)
            if item["id"] == "business_rule_spec_coverage"
        )
        self.assertFalse(wrong_check["passed"])

    def test_fact_origin_edits_and_candidate_only_changes_block_all_gates(self) -> None:
        requirements, spec = self.make_requirements_and_spec()
        bundle = requirements["business_rule_bundle"]
        implementation_state = json.loads(json.dumps(self.state))
        implementation_state["stages"]["requirements"]["artifact"] = requirements
        implementation_state["stages"]["spec"]["artifact"] = spec
        implementation_state["stages"]["preview"]["artifact"] = {}
        changed_policy = "Refunds up to four minor units may be accepted.\n"
        with (
            patch.object(Factory, "_require_issue_adopted"),
            patch.object(
                Factory,
                "_approved_issue_binding",
                return_value=self.synthetic_issue_binding(implementation_state["issue"]),
            ),
            patch.object(
                self.factory,
                "_worker",
                return_value=(
                    {
                        "summary": "Try to edit the approved policy fact.",
                        "edits": [{"path": "policy.md", "content": changed_policy}],
                    },
                    {"session_id": "origin-edit-worker"},
                ),
            ),
        ):
            with self.assertRaisesRegex(WorkflowError, "fact origin"):
                self.factory._implement(implementation_state, implementation_state["run_id"])

        candidate_result = branch.create_review_branch(
            self.repo,
            self.revision,
            "d" * 32,
            [{"path": "policy.md", "content": changed_policy}],
        )
        candidate_state = json.loads(json.dumps(self.state))
        candidate_state["stages"]["requirements"]["status"] = "passed"
        candidate_state["stages"]["requirements"]["artifact"] = requirements
        candidate_state["stages"]["spec"]["artifact"] = spec
        candidate_state["stages"]["preview"]["artifact"] = {
            "commit": candidate_result["commit"],
            "health": {"image_id": "sha256:" + "a" * 64},
            "snapshot_digest": "c" * 64,
            "recipe_digest": self.factory.recipe_digest,
        }
        with self.assertRaisesRegex(WorkflowError, "fact origin"):
            self.factory._pinned_business_rule_bundle(candidate_state)

        with patch.object(self.factory.store, "load", return_value=candidate_state):
            for operation in (
                lambda: self.factory.require_operator_approval(candidate_state["run_id"], "verify"),
                lambda: self.factory.approve_stage(candidate_state["run_id"], "verify"),
                lambda: self.factory.run_stage(candidate_state["run_id"], "verify"),
                lambda: self.factory.serve(candidate_state["run_id"]),
                lambda: self.factory._report_markdown(candidate_state["run_id"], candidate_state),
            ):
                with self.subTest(operation=operation), self.assertRaisesRegex(WorkflowError, "fact origin"):
                    operation()

        with (
            patch.object(self.factory, "_review_prerequisites", return_value={}),
            patch.object(self.factory, "_review_artifact_summary", return_value={}),
        ):
            with self.assertRaisesRegex(WorkflowError, "fact origin"):
                self.factory._review_once("verify", {}, candidate_state)

        with self.assertRaisesRegex(delivery.DeliveryError, "fact origin"):
            delivery._business_rule_receipt_data(
                self.repo,
                candidate_state,
                requirements,
                {"business_rule_plan_sha256": bundle["plan_sha256"]},
                spec,
                {
                    **candidate_state["stages"]["preview"]["artifact"],
                    "recipe": self.recipe,
                    "business_rule_plan_sha256": bundle["plan_sha256"],
                },
                {"business_rule_plan_sha256": bundle["plan_sha256"]},
            )

    def test_changed_approved_recipe_cannot_drop_the_bound_check_id(self) -> None:
        requirements, _spec = self.make_requirements_and_spec()
        changed_recipe = json.loads(json.dumps(self.recipe))
        changed_recipe["checks"] = [item for item in changed_recipe["checks"] if item["id"] != "refund-observer"]
        changed_recipe["checks"].append({
            "id": "other-observer",
            "category": "acceptance",
            "description": "An unrelated acceptance check.",
            "argv": ["python3", "-I", "-c", "print('ok')"],
        })
        changed_factory = Factory(self.repo, self.agent, recipe=changed_recipe)
        with self.assertRaisesRegex(WorkflowError, "typed business rule"):
            changed_factory._business_rule_recipe_check_ids(
                requirements["business_rule_bundle"],
                preview.normalize_recipe(changed_recipe),
                workflow._canonical_digest(preview.normalize_recipe(changed_recipe)),
            )

    def test_independent_host_comparison_runs_real_candidate_and_failed_boundary_blocks(self) -> None:
        requirements, spec = self.make_requirements_and_spec()
        bundle = requirements["business_rule_bundle"]
        raw_plan = business_rules.resolve(
            self.repo,
            _ISSUE,
            self.revision,
            [item["path"] for item in self.analysis["files"]],
        )[0]
        candidate = Path(self.temporary.name) / "candidate"
        candidate.mkdir()
        shutil.copyfile(self.root / "business.py", candidate / "business.py")
        deployment = _LocalRecipeDeployment(candidate, self.recipe)
        raw_result = business_rules.verify(deployment, self.recipe, raw_plan)
        safe_result = workflow._business_rule_public_case_results(raw_result, raw_plan)
        self.assertTrue(safe_result["passed"])
        self.assertTrue(all(item["matched"] for item in safe_result["case_summaries"]))

        self.state["stages"]["requirements"]["artifact"] = requirements
        self.state["stages"]["spec"]["artifact"] = spec
        candidate_source = (self.root / "business.py").read_text(encoding="utf-8")
        candidate_commit = branch.create_review_branch(
            self.repo,
            self.revision,
            "e" * 32,
            [{
                "path": "business.py",
                "content": candidate_source + "\n# candidate dependency edit\n",
            }],
        )["commit"]
        snapshot_digest = "c" * 64
        recipe_digest = self.factory.recipe_digest
        verification = {
            "plan_sha256": bundle["plan_sha256"],
            "candidate_commit": candidate_commit,
            "image_id": deployment.image_id,
            "snapshot_digest": snapshot_digest,
            "recipe_digest": recipe_digest,
            "passed": True,
            "rules": [{
                "binding_id": bundle["plans"][0]["binding_id"],
                "plan_sha256": bundle["plans"][0]["plan_sha256"],
                "requirement_id": bundle["plans"][0]["requirement_id"],
                "criterion_id": bundle["plans"][0]["criterion_id"],
                "check_id": "refund-observer",
                "passed": True,
                "case_summaries": safe_result["case_summaries"],
            }],
        }
        receipt_data = delivery._business_rule_receipt_data(
            self.repo,
            self.state,
            requirements,
            {"business_rule_plan_sha256": bundle["plan_sha256"]},
            spec,
            {
                "business_rule_plan_sha256": bundle["plan_sha256"],
                "recipe": self.recipe,
                "recipe_digest": recipe_digest,
                "commit": candidate_commit,
                "snapshot_digest": snapshot_digest,
                "health": {"image_id": deployment.image_id},
            },
            {
                "business_rule_plan_sha256": bundle["plan_sha256"],
                "business_rule_verification": verification,
                "checks": [{
                    "id": "refund-observer",
                    "category": "acceptance",
                    "passed": True,
                }],
            },
        )
        self.assertEqual(receipt_data["verification_gate"], "PASS")
        self.assertEqual(len(receipt_data["cases"]), len(raw_plan["cases"]))
        failed_check_verified = {
            "business_rule_plan_sha256": bundle["plan_sha256"],
            "business_rule_verification": verification,
            "checks": [],
        }
        with self.assertRaisesRegex(delivery.DeliveryError, "acceptance check"):
            delivery._business_rule_receipt_data(
                self.repo,
                self.state,
                requirements,
                {"business_rule_plan_sha256": bundle["plan_sha256"]},
                spec,
                {
                    "business_rule_plan_sha256": bundle["plan_sha256"],
                    "recipe": self.recipe,
                    "recipe_digest": recipe_digest,
                    "commit": candidate_commit,
                    "snapshot_digest": snapshot_digest,
                    "health": {"image_id": deployment.image_id},
                },
                failed_check_verified,
            )

        bad_source = (candidate / "business.py").read_text(encoding="utf-8").replace(
            "amount_minor <= limit_minor", "amount_minor < limit_minor"
        )
        (candidate / "business.py").write_text(bad_source, encoding="utf-8")
        failed_raw = business_rules.verify(
            _LocalRecipeDeployment(candidate, self.recipe), self.recipe, raw_plan
        )
        failed_safe = workflow._business_rule_public_case_results(failed_raw, raw_plan)
        self.assertFalse(failed_safe["passed"])
        at_limit = next(item for item in failed_safe["case_summaries"] if item["case_id"] == "at_limit")
        self.assertFalse(at_limit["matched"])

        preview_artifact = {
            "commit": "b" * 40,
            "recipe_digest": self.factory.recipe_digest,
            "snapshot_digest": "c" * 64,
            "health": {"image_id": deployment.image_id},
            "operator_scenario_sha256": None,
        }
        result_artifact = {
            "commit": preview_artifact["commit"],
            "recipe_digest": preview_artifact["recipe_digest"],
            "snapshot_digest": preview_artifact["snapshot_digest"],
            "checks": [{"id": "refund-observer", "category": "acceptance", "passed": True}],
            "deterministic_checks": [],
            "operator_scenario_sha256": None,
            "operator_scenario_checks": [],
            "business_rule_plan_sha256": bundle["plan_sha256"],
            "business_rule_verification": {
                "plan_sha256": bundle["plan_sha256"],
                "candidate_commit": preview_artifact["commit"],
                "image_id": deployment.image_id,
                "snapshot_digest": preview_artifact["snapshot_digest"],
                "recipe_digest": preview_artifact["recipe_digest"],
                "passed": False,
                "rules": [{
                    "binding_id": bundle["plans"][0]["binding_id"],
                    "plan_sha256": bundle["plans"][0]["plan_sha256"],
                    "requirement_id": bundle["plans"][0]["requirement_id"],
                    "criterion_id": bundle["plans"][0]["criterion_id"],
                    "check_id": "refund-observer",
                    "passed": False,
                    "case_summaries": failed_safe["case_summaries"],
                }],
            },
        }
        self.state["stages"]["requirements"]["artifact"] = requirements
        self.state["stages"]["spec"]["artifact"] = spec
        self.state["stages"]["preview"]["artifact"] = preview_artifact
        verify_checks = self.factory._stage_checks("verify", result_artifact, self.state)
        self.assertFalse(next(item for item in verify_checks if item["id"] == "business_rule:REQ-990")["passed"])

        malformed = json.loads(json.dumps(failed_raw))
        malformed[0]["case_summaries"].pop()
        with self.assertRaises(WorkflowError):
            workflow._business_rule_public_case_results(malformed, raw_plan)

    def test_invalidated_binding_blocks_direct_resume_approval_and_serve_paths(self) -> None:
        requirements, _spec = self.make_requirements_and_spec()
        self.state["stages"]["requirements"]["artifact"] = requirements
        business_rules.invalidate(
            self.repo,
            binding_id=self.binding["id"],
            revision=self.revision,
            reviewer="operator-reviewer",
            reason="Invalidate for the stale-resume test.",
        )
        with patch.object(self.factory.store, "load", return_value=self.state):
            for operation in (
                lambda: self.factory.require_operator_approval(self.state["run_id"], "spec"),
                lambda: self.factory.approve_stage(self.state["run_id"], "spec"),
                lambda: self.factory.run_stage(self.state["run_id"], "spec"),
                lambda: self.factory.serve(self.state["run_id"]),
            ):
                with self.subTest(operation=operation), self.assertRaises(WorkflowError):
                    operation()

    def test_late_binding_blocks_legacy_run_but_no_binding_keeps_legacy_path(self) -> None:
        issue = {
            **_ISSUE,
            "number": 13,
            "url": "https://github.com/example/rules/issues/13",
        }
        state = json.loads(json.dumps(self.state))
        state["issue"] = issue
        state["issue_sha256"] = workflow.issue_intake.canonical_sha256(issue)
        state["stages"]["requirements"]["artifact"] = {}
        with patch.object(
            Factory,
            "_approved_issue_binding",
            return_value=self.synthetic_issue_binding(issue),
        ):
            legacy_requirements = self.factory._requirements(state, state["run_id"])
        self.assertNotIn("business_rule_bundle", legacy_requirements)
        state["stages"]["requirements"]["artifact"] = legacy_requirements
        self.assertIsNone(self.factory._pinned_business_rule_bundle(state)[0])
        self.assertIsNone(
            delivery._business_rule_receipt_data(
                self.repo, state, {}, {}, {}, {}, {}
            )
        )

        business_rules.add(
            self.repo,
            issue=issue,
            system="payments.refunds",
            revision=self.revision,
            rule_id=self.rule["id"],
            dependency_paths=["business.py", "check.py"],
            predicate={
                "op": "le",
                "metric": "amount_minor",
                "event_model": "single_refund",
                "limit_minor": 5,
                "min_minor": 0,
                "max_minor": 10,
                "currency": "USD",
            },
            recipe=self.recipe,
            check_id="refund-observer",
            reviewer="operator-reviewer",
            approved=True,
        )
        with self.assertRaisesRegex(WorkflowError, "attached after requirements"):
            self.factory._pinned_business_rule_bundle(state)
        with self.assertRaisesRegex(delivery.DeliveryError, "attached after requirements"):
            delivery._business_rule_receipt_data(
                self.repo, state, {}, {}, {}, {}, {}
            )

    @unittest.skipUnless(
        os.environ.get("FACTORY_TEST_DOCKER") == "1",
        "set FACTORY_TEST_DOCKER=1 to run the live business-rule pipeline in Docker",
    )
    def test_docker_pipeline_verifies_live_binding_and_includes_it_in_report_and_receipt(self) -> None:
        run_id = self.factory.new_run()
        issue_fixture = Path(self.temporary.name) / "issue.json"
        issue_fixture.write_text(json.dumps(_ISSUE), encoding="utf-8")
        with patch(
            "factory.workflow._default_snapshot_root",
            return_value=Path(self.temporary.name) / "snapshots",
        ):
            self.factory.run_stage(run_id, "analyze")
            self.factory.run_stage(run_id, "graph")
            self.factory.bind_issue(run_id, "example/rules#12", issue_fixture)
            triage = self.factory.triage_issue_intake(run_id)
            self.assertEqual(triage["decision"], "adopt")
            for stage in STAGES[2:]:
                if stage == "preview":
                    self.factory.approve_stage(
                        run_id,
                        "implement",
                        rollback_plan=(
                            "Revert the candidate commit to restore the prior release. "
                            "Verify the prior release with the mapped acceptance check."
                        ),
                    )
                self.factory.run_stage(run_id, stage)

            state = self.factory.store.load(run_id)
            self.assertEqual(
                {stage: state["stages"][stage]["status"] for stage in STAGES},
                {stage: "passed" for stage in STAGES},
            )
            requirements = state["stages"]["requirements"]["artifact"]
            implementation = state["stages"]["implement"]["artifact"]
            self.assertEqual(implementation["change_risk"]["band"], "high")
            change_risk_reviews = state["reviews"]["implement"]["change_risk_reviews"]
            self.assertEqual([item["verdict"] for item in change_risk_reviews], ["PASS", "PASS"])
            self.assertEqual(
                len({item["session_sha256"] for item in change_risk_reviews}), 2
            )
            for item in change_risk_reviews:
                self.assertIn(
                    "change_risk_review_evidence_sha256:" + item["evidence_sha256"],
                    state["reviews"]["implement"]["evidence"],
                )
            verification = state["stages"]["verify"]["artifact"]["business_rule_verification"]
            self.assertEqual(requirements["business_rule_bundle"]["plans"][0]["binding_id"], self.binding["id"])
            self.assertEqual(
                [item["path"] for item in state["stages"]["implement"]["artifact"]["edits"]],
                ["business.py"],
            )
            workflow._business_rule_origin_guard(
                self.repo,
                requirements["business_rule_bundle"],
                self.revision,
                candidate_commit=state["stages"]["preview"]["artifact"]["commit"],
            )
            self.assertTrue(verification["passed"])
            self.assertEqual(
                [item["case_id"] for item in verification["rules"][0]["case_summaries"]],
                [item["case_id"] for item in business_rules.resolve(
                    self.repo,
                    _ISSUE,
                    self.revision,
                    [item["path"] for item in self.analysis["files"]],
                )[0]["cases"]],
            )
            report = state["stages"]["report"]["artifact"]["markdown"]
            self.assertIn(requirements["business_rule_bundle"]["plan_sha256"], report)
            self.assertIn(self.rule["id"], report)
            self.assertIn("at_limit", report)

            receipt = delivery.create_receipt(self.repo, self.factory.store, run_id)
            self.assertEqual(receipt["business_rules"]["verification_gate"], "PASS")
            self.assertEqual(len(receipt["business_rules"]["cases"]), len(verification["rules"][0]["case_summaries"]))
            self.assertEqual(delivery.verify_receipt(receipt)["receipt_sha256"], receipt["receipt_sha256"])


if __name__ == "__main__":
    unittest.main()
