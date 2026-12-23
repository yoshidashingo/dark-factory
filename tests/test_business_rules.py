import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from factory import business_rules, knowledge, preview
from factory.sources import Repository


_RECIPE = {
    "version": 1,
    "image": "python:3.12-slim",
    "argv": ["python3", "server.py"],
    "port": 8765,
    "health_path": "/health",
    "checks": [{
        "id": "refund-observer",
        "category": "acceptance",
        "description": "Run the frozen single-refund observer over structured cases.",
        "argv": ["python3", "-I", "-c", "import sys; sys.stdin.read()"],
    }],
}
_ISSUE = {
    "repository": "example/rules",
    "number": 12,
    "url": "https://github.com/example/rules/issues/12",
}


class _Observer:
    def __init__(self, limit=5, *, strict=False, malformed=False, clear_on_reject=False):
        self.limit = limit
        self.strict = strict
        self.malformed = malformed
        self.clear_on_reject = clear_on_reject
        self.calls = []

    def run_business_rule_observer(self, check_id, cases):
        self.calls.append((check_id, json.loads(json.dumps(cases))))
        if self.malformed:
            return {
                "returncode": 0,
                "timed_out": False,
                "stdout_truncated": False,
                "stdout": json.dumps({"passed": True}),
            }
        results = []
        for case in cases:
            amount = case["amount_minor"]
            accepted = type(amount) is int and 0 <= amount and (
                amount < self.limit if self.strict else amount <= self.limit
            )
            initial_ledger = list(case["initial_ledger"])
            ledger = (
                initial_ledger + [amount] if accepted
                else [] if self.clear_on_reject
                else initial_ledger
            )
            results.append({
                "case_id": case["case_id"],
                "accepted": accepted,
                "ledger": ledger,
                "total_minor": sum(ledger),
            })
        return {
            "returncode": 0,
            "timed_out": False,
            "stdout_truncated": False,
            "stdout": json.dumps({"schema_version": 1, "cases": results}),
        }


class BusinessRuleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        self.git("remote", "add", "origin", "https://github.com/example/rules.git")
        self.write("policy.md", "Refunds up to five minor units may be accepted.\n")
        self.write("business.py", "def refund(amount_minor):\n    return amount_minor <= 5\n")
        self.write("check.py", "pass\n")
        self.write("server.py", "pass\n")
        self.commit("initial")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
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
            text="Accept one refund when amount_minor is at most the limit.",
            reviewer="rule-reviewer",
            approved=True,
        )

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "strict").strip()

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, message, paths=None):
        selected = paths or ["policy.md", "business.py", "check.py", "server.py"]
        self.git("add", "--", *selected)
        self.git("commit", "-m", message)

    def binding(self, **overrides):
        values = {
            "repo": self.repo,
            "issue": _ISSUE,
            "system": "payments.refunds",
            "revision": self.revision,
            "rule_id": self.rule["id"],
            "dependency_paths": ["business.py", "check.py"],
            "predicate": {
                "op": "le",
                "metric": "amount_minor",
                "event_model": "single_refund",
                "limit_minor": 5,
                "min_minor": 0,
                "max_minor": 10,
                "currency": "USD",
            },
            "recipe": _RECIPE,
            "check_id": "refund-observer",
            "reviewer": "machine-operator",
            "approved": True,
        }
        values.update(overrides)
        return business_rules.add(**values)

    def resolve(self, *, revision=None, allowed=None, issue=None):
        return business_rules.resolve(
            self.repo,
            _ISSUE if issue is None else issue,
            revision or self.revision,
            ["policy.md", "business.py", "check.py"] if allowed is None else allowed,
        )

    def test_approval_is_private_and_resolves_exact_ticket_and_current_provenance(self):
        approved = self.binding(legacy_text="Legacy threshold note, private to the operator store.")
        self.assertEqual(approved["status"], "approved")
        store = self.repo.state_dir / "knowledge" / "machine_rules.json"
        records = knowledge._read_records(store, "machine_rules")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["legacy_text"], "Legacy threshold note, private to the operator store.")
        self.assertEqual(records[0]["origin"]["blob"], self.fact["blob"])
        self.assertEqual(records[0]["origin"]["sha256"], self.fact["evidence_sha256"])
        self.assertEqual(records[0]["reviewers"], {
            "operator": "machine-operator", "rule": "rule-reviewer", "fact": "fact-reviewer",
        })
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)

        plans = self.resolve()
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["scope"], {
            "repository": "example/rules",
            "issue_number": 12,
            "canonical_url": _ISSUE["url"],
            "system": "payments.refunds",
            "revision": self.revision,
        })
        self.assertEqual(plan["binding"]["knowledge_id"], self.rule["id"])
        self.assertEqual(plan["binding"]["fact_id"], self.fact["id"])
        self.assertEqual(plan["binding"]["origin"]["path"], "policy.md")
        self.assertEqual(plan["predicate"]["limit_minor"], 5)
        self.assertEqual(plan["affected_paths"], [])
        self.assertEqual(
            [item["case_id"] for item in plan["cases"]],
            ["zero", "limit_minus_one", "at_limit", "limit_plus_one", "upper_bound",
             "negative_one", "upper_bound_plus_one", "limit_plus_one_seeded"],
        )
        self.assertTrue(all("expected" not in item and "accepted" not in item for item in plan["cases"]))
        self.assertRegex(plan["expectation_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("initial_ledger", json.dumps(plan))
        self.assertNotIn('"expected"', json.dumps(plan))
        self.assertRegex(business_rules.plan_digest(plan), r"^[0-9a-f]{64}$")

        other = dict(_ISSUE, number=13, url="https://github.com/example/rules/issues/13")
        self.assertEqual(self.resolve(issue=other), [])

    def test_legacy_issue_without_github_origin_returns_no_plan(self):
        no_origin_root = Path(self.temporary.name) / "legacy"
        no_origin_root.mkdir()
        subprocess.run(["git", "-C", str(no_origin_root), "init"], check=True, stdout=subprocess.PIPE)
        subprocess.run(["git", "-C", str(no_origin_root), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(no_origin_root), "config", "user.name", "Test"], check=True)
        (no_origin_root / "README.md").write_text("legacy\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(no_origin_root), "add", "--", "README.md"], check=True)
        subprocess.run(["git", "-C", str(no_origin_root), "commit", "-m", "legacy"], check=True, stdout=subprocess.PIPE)
        legacy = Repository(no_origin_root)
        self.assertEqual(business_rules.resolve(legacy, _ISSUE, legacy.revision, []), [])

    def test_resolution_requires_all_granted_paths_and_exact_scope(self):
        self.binding()
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.resolve(self.repo, _ISSUE, self.revision, ["business.py", "check.py"])
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.resolve(
                self.repo,
                dict(_ISSUE, repository="other/repo"),
                self.revision,
                ["policy.md", "business.py", "check.py"],
            )
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.resolve(self.repo, _ISSUE, self.revision, None)

    def test_candidate_path_cannot_supply_or_replace_the_observer(self):
        candidate_recipe = {
            **_RECIPE,
            "checks": [{
                "id": "refund-observer",
                "category": "acceptance",
                "description": "Candidate-controlled observer must be refused.",
                "argv": ["python3", "-I", "/workspace/check.py"],
            }],
        }
        with self.assertRaises(business_rules.BusinessRuleError):
            self.binding(recipe=candidate_recipe)

    def test_multiple_current_rules_for_one_ticket_resolve_in_stable_order(self):
        second_rule = knowledge.add_rule(
            self.repo,
            system="payments.refunds",
            fact_id=self.fact["id"],
            text="A second reviewed rule for the same ticket.",
            reviewer="second-rule-reviewer",
            approved=True,
        )
        self.binding()
        second = self.binding(rule_id=second_rule["id"])
        plans = self.resolve()
        self.assertEqual(len(plans), 2)
        self.assertEqual([item["binding_id"] for item in plans], sorted(item["binding_id"] for item in plans))
        self.assertEqual({item["binding"]["rule_id"] for item in plans}, {self.rule["id"], second_rule["id"]})
        self.assertEqual(second["status"], "approved")

    def test_ambiguous_ticket_systems_fail_closed(self):
        self.binding()
        store = self.repo.state_dir / "knowledge" / "machine_rules.json"
        records = knowledge._read_records(store, "machine_rules")
        other = dict(records[0], system="payments.other")
        payload = {key: value for key, value in other.items() if key not in {
            "id", "invalidated_at", "invalidation_reason", "invalidated_by", "legacy_text",
        }}
        other["id"] = "machine-rule:" + business_rules._sha256(payload)
        records.append(other)
        knowledge._write_records(store, "machine_rules", records)
        with self.assertRaisesRegex(business_rules.BusinessRuleError, "ambiguous"):
            self.resolve()

    def test_bad_integer_bounds_and_machine_paths_are_rejected(self):
        invalid_predicates = [
            {**self.binding_values(), "limit_minor": True},
            {**self.binding_values(), "limit_minor": -1},
            {**self.binding_values(), "limit_minor": 11},
            {**self.binding_values(), "max_minor": 0},
            {**self.binding_values(), "min_minor": 1},
            {**self.binding_values(), "currency": "usd"},
        ]
        for predicate in invalid_predicates:
            with self.subTest(predicate=predicate), self.assertRaises(business_rules.BusinessRuleError):
                business_rules._predicate(predicate)
        for bad_path in ("../policy.md", "CON.txt", "business.py.", "private/secret.txt"):
            with self.subTest(path=bad_path), self.assertRaises(business_rules.BusinessRuleError):
                self.binding(dependency_paths=[bad_path])

    def test_zero_upper_bound_equality_and_plus_minus_one_cases(self):
        zero_limit = business_rules._predicate({
            **self.binding_values(), "limit_minor": 0,
        })
        zero_cases = business_rules._make_cases(zero_limit)
        self.assertEqual(
            [(item["case_id"], item["amount_minor"]) for item in zero_cases],
            [("zero", 0), ("at_limit", 0), ("limit_plus_one", 1),
             ("upper_bound", 10), ("negative_one", -1), ("upper_bound_plus_one", 11),
             ("limit_plus_one_seeded", 1)],
        )
        self.assertLessEqual(len(zero_cases), business_rules.MAX_OBSERVER_CASES)
        self.assertEqual(business_rules._expected(0, zero_limit), {
            "accepted": True, "ledger": [0], "total_minor": 0,
        })
        self.assertEqual(business_rules._expected(1, zero_limit), {
            "accepted": False, "ledger": [], "total_minor": 0,
        })
        max_limit = business_rules._predicate({
            **self.binding_values(),
            "limit_minor": business_rules.MAX_MINOR_UNITS,
            "max_minor": business_rules.MAX_MINOR_UNITS,
        })
        max_cases = business_rules._make_cases(max_limit)
        self.assertFalse(any(item["case_id"] == "limit_plus_one" for item in max_cases))
        self.assertEqual(max_cases[-1], {"case_id": "negative_one_seeded", "amount_minor": -1})
        self.assertEqual(business_rules._observer_cases(max_limit)[-1]["initial_ledger"], [1])
        self.assertLessEqual(len(max_cases), business_rules.MAX_OBSERVER_CASES)
        self.assertEqual(
            business_rules._expected(business_rules.MAX_MINOR_UNITS, max_limit),
            {"accepted": True, "ledger": [business_rules.MAX_MINOR_UNITS],
             "total_minor": business_rules.MAX_MINOR_UNITS},
        )
        self.assertEqual(
            business_rules._expected(business_rules.MAX_MINOR_UNITS + 1, max_limit),
            {"accepted": False, "ledger": [], "total_minor": 0},
        )

    def test_operator_cli_approves_lists_and_invalidates_exact_binding(self):
        recipe_path = Path(self.temporary.name) / "machine-recipe.json"
        recipe_path.write_text(json.dumps(_RECIPE), encoding="utf-8")
        output = StringIO()
        with redirect_stdout(output):
            add_status = knowledge.main([
                "machine-rules", "add",
                "--repo", str(self.root), "--revision", self.revision,
                "--issue-url", _ISSUE["url"], "--issue-number", str(_ISSUE["number"]),
                "--system", "payments.refunds", "--rule-id", self.rule["id"],
                "--dependency-path", "business.py", "--dependency-path", "check.py",
                "--limit-minor", "5", "--max-minor", "10", "--currency", "USD",
                "--check-id", "refund-observer", "--recipe", str(recipe_path),
                "--reviewer", "machine-operator", "--approve",
            ])
        self.assertEqual(add_status, 0)
        approved = json.loads(output.getvalue())
        self.assertEqual(approved["status"], "approved")
        output = StringIO()
        with redirect_stdout(output):
            list_status = knowledge.main([
                "machine-rules", "list",
                "--repo", str(self.root), "--revision", self.revision,
                "--issue-url", _ISSUE["url"], "--issue-number", str(_ISSUE["number"]),
                "--allowed-path", "policy.md", "--allowed-path", "business.py",
                "--allowed-path", "check.py",
            ])
        self.assertEqual(list_status, 0)
        listed = json.loads(output.getvalue())
        self.assertEqual(len(listed), 1)
        self.assertNotIn("legacy_text", json.dumps(listed))
        output = StringIO()
        with redirect_stdout(output):
            impact_status = knowledge.main([
                "machine-rules", "impact",
                "--repo", str(self.root), "--revision", self.revision,
                "--issue-url", _ISSUE["url"], "--issue-number", str(_ISSUE["number"]),
            ])
        self.assertEqual(impact_status, 0)
        self.assertEqual(json.loads(output.getvalue())[0]["status"], "current")
        output = StringIO()
        with redirect_stdout(output):
            invalidate_status = knowledge.main([
                "machine-rules", "invalidate",
                "--repo", str(self.root), "--revision", self.revision,
                "--id", approved["id"], "--reviewer", "machine-operator",
                "--reason", "Operator superseded this binding.",
            ])
        self.assertEqual(invalidate_status, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "invalidated")

    def test_invalidation_retry_publishes_the_catalog_again(self):
        binding = self.binding()
        values = {"binding_id": binding["id"], "revision": self.revision,
                  "reviewer": "machine-operator", "reason": "Superseded."}
        with patch.object(knowledge, "materialize_knowledge", side_effect=knowledge.KnowledgeError("conflict")):
            with self.assertRaises(knowledge.KnowledgeError):
                business_rules.invalidate(self.repo, **values)
        catalog = self.root / knowledge._catalog_path("payments.refunds")
        self.assertIsNone(json.loads(catalog.read_text())["machine_rules"][0]["invalidated_at"])
        saved = business_rules._read_bindings(self.repo)
        result = business_rules.invalidate(self.repo, **{**values, "reason": "Another reason."})
        self.assertEqual(result, {"id": binding["id"], "status": "invalidated", "revision": self.revision})
        self.assertEqual(json.loads(catalog.read_text())["machine_rules"][0]["invalidated_at"], self.revision)
        self.assertEqual(business_rules._read_bindings(self.repo), saved)

    @staticmethod
    def binding_values():
        return {
            "op": "le", "metric": "amount_minor", "event_model": "single_refund",
            "limit_minor": 5, "min_minor": 0, "max_minor": 10, "currency": "USD",
        }

    def test_actual_operation_and_resulting_state_are_compared_not_candidate_pass_flag(self):
        self.binding()
        plan = self.resolve()[0]
        observer = _Observer()
        summaries = business_rules.verify(observer, _RECIPE, plan)
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertTrue(summary["passed"])
        self.assertEqual(summary["plan_digest"], business_rules.plan_digest(plan))
        self.assertEqual(summary["binding_id"], plan["binding_id"])
        self.assertEqual(summary["check_id"], "refund-observer")
        self.assertTrue(all(item["matched"] for item in summary["case_summaries"]))
        self.assertEqual(observer.calls[0][0], "refund-observer")
        self.assertEqual(
            [{key: item[key] for key in ("case_id", "amount_minor")} for item in observer.calls[0][1]],
            plan["cases"],
        )
        seeded = next(item for item in observer.calls[0][1] if item["case_id"] == "limit_plus_one_seeded")
        self.assertEqual(seeded["initial_ledger"], [1])
        self.assertTrue(all("expected" not in item for item in observer.calls[0][1]))
        serialized = json.dumps(summary)
        for secret_field in ("amount_minor", "ledger", "total_minor", "expected", "stdout"):
            self.assertNotIn(secret_field, serialized)

        changed = _Observer(strict=True)
        failed = business_rules.verify(changed, _RECIPE, plan)[0]
        self.assertFalse(failed["passed"])
        at_limit = next(item for item in failed["case_summaries"] if item["case_id"] == "at_limit")
        self.assertFalse(at_limit["accepted_match"])
        self.assertFalse(at_limit["state_match"])

        clears = _Observer(clear_on_reject=True)
        cleared = business_rules.verify(clears, _RECIPE, plan)[0]
        self.assertFalse(cleared["passed"])
        seeded_result = next(
            item for item in cleared["case_summaries"]
            if item["case_id"] == "limit_plus_one_seeded"
        )
        self.assertTrue(seeded_result["accepted_match"])
        self.assertFalse(seeded_result["state_match"])

    def test_malformed_candidate_output_and_tampered_plan_block(self):
        self.binding()
        plan = self.resolve()[0]
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.verify(_Observer(malformed=True), _RECIPE, plan)
        tampered = json.loads(json.dumps(plan))
        tampered["predicate"]["limit_minor"] = 4
        tampered["cases"] = business_rules._make_cases(tampered["predicate"])
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.verify(_Observer(limit=4), _RECIPE, tampered)
        tampered_digest = json.loads(json.dumps(plan))
        tampered_digest["expectation_sha256"] = "0" * 64
        with self.assertRaisesRegex(business_rules.BusinessRuleError, "expectations"):
            business_rules.verify(_Observer(), _RECIPE, tampered_digest)
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.verify(_Observer(), {**_RECIPE, "image": "python:3.11-slim"}, plan)

    def test_reapproval_is_explicit_and_invalidated_records_stay_historical(self):
        binding = self.binding()
        self.assertEqual(
            self.binding()["status"],
            "already_approved",
        )
        business_rules.invalidate(
            self.repo, binding_id=binding["id"], revision=self.revision,
            reviewer="machine-operator", reason="Revisit the approved machine binding.",
        )
        with self.assertRaises(business_rules.BusinessRuleError):
            self.resolve()
        with self.assertRaises(business_rules.BusinessRuleError):
            self.binding()
        reapproved = self.binding(reapprove=True)
        self.assertNotEqual(reapproved["id"], binding["id"])
        self.assertEqual(reapproved["status"], "approved")

    def test_stale_knowledge_blocks_resolution_but_pinned_impact_lists_changed_paths(self):
        self.binding()
        self.write("business.py", "def refund(amount_minor):\n    return amount_minor < 5\n")
        self.commit("change dependency", ["business.py"])
        updated = Repository(self.root)
        impacts = business_rules.impact(updated, _ISSUE, updated.revision)
        self.assertEqual(len(impacts), 1)
        self.assertEqual(impacts[0]["status"], "stale_knowledge")
        self.assertEqual(impacts[0]["changed_dependency_paths"], ["business.py"])
        self.assertFalse(impacts[0]["backing_fact_changed"])
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.resolve(
                updated, _ISSUE, updated.revision,
                ["policy.md", "business.py", "check.py"],
            )

    def test_stale_active_binding_must_be_invalidated_before_a_new_current_approval(self):
        old_binding = self.binding()
        self.write("business.py", "def refund(amount_minor):\n    return amount_minor <= 6\n")
        self.commit("unrelated current implementation", ["business.py"])
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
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
            text="Accept one refund when amount_minor is at most the limit.",
            reviewer="rule-reviewer",
            approved=True,
        )
        with self.assertRaisesRegex(business_rules.BusinessRuleError, "explicitly invalidated"):
            self.binding()
        business_rules.invalidate(
            self.repo,
            binding_id=old_binding["id"],
            revision=self.revision,
            reviewer="machine-operator",
            reason="The source revision changed; operator is reviewing a new binding.",
        )
        self.assertEqual(self.binding()["status"], "approved")

    def test_backing_fact_change_is_reported_and_never_reapproved_silently(self):
        self.binding()
        self.write("policy.md", "Refunds up to four minor units may be accepted.\n")
        self.commit("change backing fact", ["policy.md"])
        updated = Repository(self.root)
        impacts = business_rules.impact(updated, _ISSUE, updated.revision)
        self.assertTrue(impacts[0]["backing_fact_changed"])
        with self.assertRaises(business_rules.BusinessRuleError):
            business_rules.resolve(
                updated, _ISSUE, updated.revision,
                ["policy.md", "business.py", "check.py"],
            )

    def test_preview_observer_runs_configured_argv_with_structured_stdin_only(self):
        deployment = object.__new__(preview.PreviewDeployment)
        deployment._closed = False
        deployment.container_id = "a" * 12
        deployment.recipe = preview.normalize_recipe(_RECIPE)
        output = {
            "returncode": 0, "timed_out": False, "stdout": "{}",
            "stdout_truncated": False,
        }
        with patch.object(preview.PreviewDeployment, "_docker", return_value=output) as docker:
            result = deployment.run_business_rule_observer(
                "refund-observer", [
                    {"case_id": "at_limit", "amount_minor": 5},
                    {"case_id": "limit_plus_one_seeded", "amount_minor": 6, "initial_ledger": [1]},
                ],
            )
        self.assertEqual(result, output)
        args = docker.call_args.args
        self.assertEqual(args[:5], ("exec", "-i", "--workdir", "/workspace", "a" * 12))
        self.assertEqual(args[5:], tuple(_RECIPE["checks"][0]["argv"]))
        payload = json.loads(docker.call_args.kwargs["input_data"])
        self.assertEqual(payload, {
            "schema_version": 1,
            "cases": [
                {"case_id": "at_limit", "amount_minor": 5, "initial_ledger": []},
                {"case_id": "limit_plus_one_seeded", "amount_minor": 6, "initial_ledger": [1]},
            ],
        })
        self.assertNotIn("expected", payload)

    def test_bounded_process_supports_structured_stdin_and_normal_no_stdin_run(self):
        with_stdin = preview._bounded_process(
            [sys.executable, "-c", "import sys; print(sys.stdin.read(), end='')"],
            timeout=5,
            input_data=b"structured case",
        )
        self.assertEqual(with_stdin["returncode"], 0)
        self.assertEqual(with_stdin["stdout"], "structured case")
        without_stdin = preview._bounded_process(
            [sys.executable, "-c", "import sys; print(sys.stdin.isatty())"],
            timeout=5,
        )
        self.assertEqual(without_stdin["returncode"], 0)

    @unittest.skipUnless(os.environ.get("FACTORY_TEST_DOCKER") == "1", "set FACTORY_TEST_DOCKER=1 for the local Docker observer e2e")
    def test_docker_e2e_accepts_correct_comparator_and_rejects_changed_comparator(self):
        image = "python:3.12-slim"
        os.chmod(self.temporary.name, 0o755)
        environment = preview._docker_environment()
        _context, endpoint, environment = preview._check_local_docker(environment)
        image_result = preview._bounded_process(
            ["docker", "--host", endpoint, "image", "inspect", image, "--format", preview._IMAGE_INSPECT_FORMAT],
            timeout=preview._DOCKER_TIMEOUT,
            environment=environment,
        )
        if image_result["returncode"] != 0 or image_result["timed_out"]:
            self.fail("configured local Docker image is unavailable")
        image_id = image_result["stdout"].strip()
        self.assertRegex(image_id, r"^sha256:[0-9a-f]{64}$")

        operation = (
            "def refund(amount_minor, limit_minor, initial_ledger):\n"
            "    accepted = type(amount_minor) is int and 0 <= amount_minor <= limit_minor\n"
            "    ledger = initial_ledger + [amount_minor] if accepted else initial_ledger\n"
            "    return accepted, ledger, sum(ledger)\n"
        )
        server = (
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *args): pass\n"
            "HTTPServer(('0.0.0.0', 8765), Handler).serve_forever()\n"
        )
        observer = (
            "import importlib.util,json,sys; raw=sys.stdin.read(); "
            "sys.exit(0) if not raw.strip() else None; "
            "spec=importlib.util.spec_from_file_location('business','/workspace/business.py'); "
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
            "data=json.loads(raw); "
            "rows=[(case,module.refund(case['amount_minor'],5,case['initial_ledger'])) for case in data['cases']]; "
            "print(json.dumps(dict(schema_version=1,cases=[dict(case_id=case['case_id'],accepted=result[0],"
            "ledger=result[1],total_minor=result[2]) for case,result in rows]),separators=(',',':')))"
        )
        check = "print('candidate-controlled observer must be ignored')\n"
        self.write("business.py", operation)
        self.write("check.py", check)
        self.write("server.py", server)
        self.commit("docker observer fixture", ["business.py", "check.py", "server.py"])
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.fact = knowledge.add_fact(
            self.repo, system="payments.refunds", revision=self.revision, path="policy.md",
            start_line=1, end_line=1, text="Refunds up to five minor units may be accepted.",
            reviewer="fact-reviewer", approved=True,
        )
        self.rule = knowledge.add_rule(
            self.repo, system="payments.refunds", fact_id=self.fact["id"],
            text="Accept one refund when amount_minor is at most the limit.",
            reviewer="rule-reviewer", approved=True,
        )
        recipe = {
            **_RECIPE,
            "image": image,
            "checks": [{
                "id": "refund-observer",
                "category": "acceptance",
                "description": "Run the recipe-pinned single-refund observer over structured cases.",
                "argv": ["python3", "-I", "-c", observer],
            }],
        }
        self.binding(recipe=recipe)
        plan = self.resolve()[0]
        snapshot = Path(self.temporary.name) / "snapshot"
        snapshot.mkdir(mode=0o755)
        for name in ("business.py", "check.py", "server.py"):
            shutil.copyfile(self.root / name, snapshot / name)
            (snapshot / name).chmod(0o644)
        runtime_recipe = {**recipe, "image": image_id}
        with preview.PreviewDeployment(snapshot, runtime_recipe) as deployment:
            ordinary_check = next(
                item for item in deployment.run_checks() if item["id"] == "refund-observer"
            )
            self.assertTrue(ordinary_check["passed"])
            correct = business_rules.verify(deployment, recipe, plan)[0]
            self.assertTrue(correct["passed"])

        changed_operation = operation.replace("<= limit_minor", "< limit_minor")
        (snapshot / "business.py").write_text(changed_operation, encoding="utf-8")
        with preview.PreviewDeployment(snapshot, runtime_recipe) as deployment:
            changed = business_rules.verify(deployment, recipe, plan)[0]
            self.assertFalse(changed["passed"])
            self.assertFalse(next(
                item for item in changed["case_summaries"] if item["case_id"] == "at_limit"
            )["matched"])

        clears_on_reject = operation.replace(
            "ledger = initial_ledger + [amount_minor] if accepted else initial_ledger",
            "ledger = initial_ledger + [amount_minor] if accepted else []",
        )
        (snapshot / "business.py").write_text(clears_on_reject, encoding="utf-8")
        with preview.PreviewDeployment(snapshot, runtime_recipe) as deployment:
            cleared = business_rules.verify(deployment, recipe, plan)[0]
            self.assertFalse(cleared["passed"])
            seeded = next(
                item for item in cleared["case_summaries"]
                if item["case_id"] == "limit_plus_one_seeded"
            )
            self.assertTrue(seeded["accepted_match"])
            self.assertFalse(seeded["state_match"])


    def test_machine_catalog_excludes_private_fields_and_tracks_invalidation(self):
        result = self.binding(legacy_text="PRIVATE_LEGACY_SENTINEL")
        path = knowledge._catalog_path("payments.refunds")
        catalog = json.loads(self.git("show", ":" + path))
        binding = catalog["machine_rules"][0]
        self.assertEqual(binding["id"], result["id"])
        self.assertEqual(binding["issue_number"], 12)
        self.assertEqual(binding["check_id"], "refund-observer")
        self.assertEqual(binding["dependency_paths"], ["business.py", "check.py"])
        for secret in ("PRIVATE_LEGACY_SENTINEL", "machine-operator", "fact-reviewer", "rule-reviewer",
                       "https://github.com", "recipe_sha256"):
            self.assertNotIn(secret, json.dumps(catalog))
        business_rules.invalidate(self.repo, binding_id=result["id"], revision=self.revision,
                                  reviewer="PRIVATE_REVIEWER", reason="PRIVATE_REASON")
        catalog = json.loads(self.git("show", ":" + path))
        self.assertEqual(catalog["machine_rules"][0]["invalidated_at"], self.revision)
        self.assertNotIn("PRIVATE_", json.dumps(catalog))


if __name__ == "__main__":
    unittest.main()
