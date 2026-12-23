"""Lean proofs and runtime checks for workflow, risk, and business invariants."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory import business_rules, knowledge, self_host
from factory.state import StateError, Store


ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
VECTOR_PATH = FORMAL / "self_host_policy_vectors.json"
MODEL_MUTATION = "  | .cancelled, .ship => .rejected\n"
MUTANT_BRANCH = "  | .cancelled, .ship => .accepted .shipped\n"
RUNTIME_GUARD = "    if state is OrderState.CANCELLED:\n        return False, state\n"
RUNTIME_MUTANT_GUARD = (
    "    if state is OrderState.CANCELLED:\n"
    "        if event is OrderEvent.SHIP:\n"
    "            return True, OrderState.SHIPPED\n"
    "        return False, state\n"
)
BUSINESS_RULES_MUTATION = "0 ≤ amount ∧ amount ≤ maximum ∧ amount ≤ limit)"
BUSINESS_RULES_MUTANT = "0 ≤ amount ∧ amount ≤ maximum ∧ amount ≥ limit)"
PYTHON_BUSINESS_RULES_COMPARATOR = 'amount <= predicate["limit_minor"]'
PYTHON_BUSINESS_RULES_MUTANT = 'amount >= predicate["limit_minor"]'


def _lean_executable() -> str | None:
    if "FACTORY_LEAN" in os.environ:
        configured = os.environ["FACTORY_LEAN"]
        executable = shutil.which(configured) if configured else None
        if not executable:
            raise RuntimeError(
                f"FACTORY_LEAN was supplied but is not executable: {configured!r}"
            )
        return executable
    return shutil.which("lean")


def _lean_environment(lean: str, module_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    search_path = [str(module_dir)]
    prefix = subprocess.run(
        [lean, "--print-prefix"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if prefix:
        search_path.append(str(Path(prefix) / "lib" / "lean"))
    if env.get("LEAN_PATH"):
        search_path.append(env["LEAN_PATH"])
    env["LEAN_PATH"] = os.pathsep.join(search_path)
    return env


def _run_lean(
    lean: str,
    module_dir: Path,
    source: Path,
    *,
    output: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [lean, "-DwarningAsError=true"]
    if output is not None:
        command.extend(["-o", str(output)])
    command.append(str(source))
    return subprocess.run(
        command,
        cwd=module_dir,
        env=_lean_environment(lean, module_dir),
        capture_output=True,
        text=True,
        check=False,
    )


def _load_runtime_module(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load runtime fixture at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _assert_cancelled_event_is_rejected(transition, state_type, event_type) -> None:
    for event in event_type:
        accepted, next_state = transition(state_type.CANCELLED, event)
        if accepted or next_state is not state_type.CANCELLED:
            raise AssertionError(
                f"cancelled order left cancelled on {event.value}: "
                f"accepted={accepted}, next_state={next_state.value}"
            )


class LeanOrderInvariantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lean = _lean_executable()
        if cls.lean is None:
            raise unittest.SkipTest(
                "Lean is not installed; set FACTORY_LEAN to opt in to proof tests"
            )
        try:
            version = subprocess.run(
                [cls.lean, "--version"], capture_output=True, text=True, check=True
            ).stdout
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"could not run Lean executable {cls.lean!r}") from exc
        if "Lean (version 4.31.0," not in version:
            raise RuntimeError(f"expected pinned Lean 4.31.0, got: {version.strip()}")

    def test_original_model_proves_cancelled_orders_reject_every_event(self):
        with tempfile.TemporaryDirectory(prefix="dark-factory-lean-") as temporary:
            module_dir = Path(temporary)
            model_source = module_dir / "OrderModel.lean"
            invariant_source = module_dir / "OrderInvariant.lean"
            model_source.write_text(
                (FORMAL / "OrderModel.lean").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            invariant_source.write_text(
                (FORMAL / "OrderInvariant.lean").read_text(encoding="utf-8"),
                encoding="utf-8",
            )

            model = _run_lean(
                self.lean,
                module_dir,
                model_source,
                output=module_dir / "OrderModel.olean",
            )
            self.assertEqual(model.returncode, 0, model.stdout + model.stderr)
            invariant = _run_lean(
                self.lean,
                module_dir,
                invariant_source,
                output=module_dir / "OrderInvariant.olean",
            )
            self.assertEqual(invariant.returncode, 0, invariant.stdout + invariant.stderr)
            self.assertIn("does not depend on any axioms", invariant.stdout)

    def test_mutant_elaborates_has_counterexample_and_breaks_unchanged_theorem(self):
        original_model = (FORMAL / "OrderModel.lean").read_text(encoding="utf-8")
        self.assertEqual(original_model.count(MODEL_MUTATION), 1)
        mutant_model = original_model.replace(MODEL_MUTATION, MUTANT_BRANCH, 1)
        self.assertNotEqual(mutant_model, original_model)

        original_invariant = (FORMAL / "OrderInvariant.lean").read_text(encoding="utf-8")
        witness_source = (
            "import OrderModel\n\n"
            "theorem mutant_can_ship_after_cancel :\n"
            "    transition .cancelled .ship = .accepted .shipped := by\n"
            "  rfl\n"
            "\n"
            "#eval transition .cancelled .ship\n"
            "#print axioms mutant_can_ship_after_cancel\n"
        )

        with tempfile.TemporaryDirectory(prefix="dark-factory-mutant-") as temporary:
            module_dir = Path(temporary)
            model_path = module_dir / "OrderModel.lean"
            invariant_path = module_dir / "OrderInvariant.lean"
            witness_path = module_dir / "MutantWitness.lean"
            model_path.write_text(mutant_model, encoding="utf-8")
            invariant_path.write_text(original_invariant, encoding="utf-8")
            witness_path.write_text(witness_source, encoding="utf-8")

            model = _run_lean(
                self.lean,
                module_dir,
                model_path,
                output=module_dir / "OrderModel.olean",
            )
            self.assertEqual(model.returncode, 0, model.stdout + model.stderr)
            witness = _run_lean(
                self.lean,
                module_dir,
                witness_path,
                output=module_dir / "MutantWitness.olean",
            )
            self.assertEqual(witness.returncode, 0, witness.stdout + witness.stderr)
            self.assertIn("accepted", witness.stdout)
            self.assertIn("shipped", witness.stdout)
            self.assertIn("does not depend on any axioms", witness.stdout)

            broken_theorem = _run_lean(
                self.lean,
                module_dir,
                invariant_path,
                output=module_dir / "BrokenInvariant.olean",
            )
            diagnostic = broken_theorem.stdout + broken_theorem.stderr
            self.assertNotEqual(broken_theorem.returncode, 0, diagnostic)
            self.assertIn("Tactic `rfl` failed", diagnostic)
            self.assertIn("case ship", diagnostic)
            self.assertIn("transition OrderState.cancelled OrderEvent.ship", diagnostic)
            self.assertIn("OrderDecision.rejected", diagnostic)



class RuntimeOrderInvariantTests(unittest.TestCase):
    def test_runtime_fixture_and_scoped_mutant_obey_same_acceptance_property(self):
        original_path = FORMAL / "runtime_order_model.py"
        original_source = original_path.read_text(encoding="utf-8")
        self.assertEqual(original_source.count(RUNTIME_GUARD), 1)
        mutant_source = original_source.replace(RUNTIME_GUARD, RUNTIME_MUTANT_GUARD, 1)
        with tempfile.TemporaryDirectory(prefix="dark-factory-runtime-mutant-") as temporary:
            runtime_dir = Path(temporary)
            original_runtime_path = runtime_dir / "runtime_order_model.py"
            mutant_path = runtime_dir / "runtime_order_model_mutant.py"
            original_runtime_path.write_text(original_source, encoding="utf-8")
            mutant_path.write_text(mutant_source, encoding="utf-8")
            original = _load_runtime_module(
                original_runtime_path, "dark_factory_order_runtime"
            )
            mutant = _load_runtime_module(mutant_path, "dark_factory_order_runtime_mutant")

            _assert_cancelled_event_is_rejected(
                original.transition, original.OrderState, original.OrderEvent
            )
            witness = mutant.transition(
                mutant.OrderState.CANCELLED, mutant.OrderEvent.SHIP
            )
            self.assertEqual(witness, (True, mutant.OrderState.SHIPPED))
            with self.assertRaisesRegex(
                AssertionError, "cancelled order left cancelled on ship"
            ):
                _assert_cancelled_event_is_rejected(
                    mutant.transition, mutant.OrderState, mutant.OrderEvent
                )


def _assert_cap_exceeded_rejected_and_unchanged(result) -> None:
    expected = {"accepted": False, "ledger": [], "total_minor": 0}
    if result != expected:
        raise AssertionError(
            f"cap-exceeded event changed the ledger or total: expected {expected!r}, got {result!r}"
        )


class BusinessRulesRuntimeInvariantTests(unittest.TestCase):
    def test_actual_runtime_comparator_and_mutant_preserve_the_unchanged_property(self):
        predicate = {"min_minor": 0, "limit_minor": 10, "max_minor": 20}
        original_result = business_rules._expected(11, predicate)
        _assert_cap_exceeded_rejected_and_unchanged(original_result)

        source_path = Path(business_rules.__file__)
        original_source = source_path.read_text(encoding="utf-8")
        self.assertEqual(original_source.count(PYTHON_BUSINESS_RULES_COMPARATOR), 1)
        mutant_source = original_source.replace(
            PYTHON_BUSINESS_RULES_COMPARATOR, PYTHON_BUSINESS_RULES_MUTANT, 1
        )
        with tempfile.TemporaryDirectory(prefix="factory-business-rules-mutant-") as temporary:
            mutant_path = Path(temporary) / "business_rules_mutant.py"
            mutant_path.write_text(mutant_source, encoding="utf-8")
            mutant_module_name = "factory.business_rules_runtime_mutant"
            try:
                mutant = _load_runtime_module(mutant_path, mutant_module_name)
                mutant_result = mutant._expected(11, predicate)
                self.assertEqual(
                    mutant_result,
                    {"accepted": True, "ledger": [11], "total_minor": 11},
                )
                with self.assertRaisesRegex(
                    AssertionError, "cap-exceeded event changed the ledger or total"
                ):
                    _assert_cap_exceeded_rejected_and_unchanged(mutant_result)
            finally:
                sys.modules.pop(mutant_module_name, None)


class SymbolReferenceProjectionRuntimeTests(unittest.TestCase):
    def test_live_projection_matches_kept_dropped_and_unresolved_vectors(self):
        vectors = (
            ("symbol:kept", {"symbol:kept", "symbol:other"}, "symbol:kept"),
            ("symbol:omitted", {"symbol:kept"}, None),
            (None, {"symbol:kept"}, None),
            (None, set(), None),
        )
        for target, retained_ids, expected in vectors:
            with self.subTest(target=target, retained_ids=retained_ids):
                self.assertEqual(
                    knowledge._retained_symbol_target(target, retained_ids), expected
                )


class StageGateRuntimeTests(unittest.TestCase):
    def test_verify_cannot_start_before_earlier_review_approvals(self):
        with tempfile.TemporaryDirectory(prefix="factory-stage-gate-runtime-") as temporary:
            store = Store(Path(temporary) / "state")
            run_id = store.create("a" * 40)
            calls: list[str] = []

            with self.assertRaisesRegex(StateError, "Stage analyze has not passed review"):
                store.run_stage(
                    run_id,
                    "verify",
                    lambda _state: calls.append("produce") or {"stage": "verify"},
                    lambda _artifact, _state: calls.append("review") or {},
                )

            self.assertEqual(calls, [])
            state = store.load(run_id)
            self.assertEqual(state["stages"]["verify"]["status"], "failed")
            self.assertEqual(state["stages"]["verify"]["attempts"], 1)


class SelfHostPolicyVectorParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vectors = json.loads(
            VECTOR_PATH.read_text(encoding="utf-8")
        )

    def test_python_live_path_predicates_match_shared_fixture(self):
        self.assertEqual(self.vectors["schema_version"], self_host.SELF_HOST_POLICY_VERSION)
        for row in self.vectors["classifications"]:
            path = row["path"]
            with self.subTest(path=path):
                self.assertEqual(self_host.classify_self_host_path(path), row["class"])
                self.assertEqual(self_host.hard_denied_path(path), row["hard_denied"])
                grantable = row["class"] in {"execution", "verification", "ordinary"}
                if grantable and not row["hard_denied"]:
                    self.assertEqual(self_host._validate_path(path), path)
                else:
                    with self.assertRaises(self_host.SelfHostError):
                        self_host._validate_path(path)

        for row in self.vectors["grant_sets"]:
            with self.subTest(paths=row["paths"]):
                self.assertIs(self_host.self_host_scope_allowed(row["paths"]), row["allowed"])
                if row["allowed"]:
                    self.assertEqual(self_host._paths(row["paths"]), sorted(row["paths"]))
                else:
                    with self.assertRaises(self_host.SelfHostError):
                        self_host._paths(row["paths"])


def _lake_executable(lean: str) -> str:
    candidate = Path(lean).resolve().parent / "lake"
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise RuntimeError(f"matching lake executable is missing beside FACTORY_LEAN: {candidate}")
    return str(candidate)


def _formal_copy(destination: Path) -> None:
    destination.mkdir()
    for item in FORMAL.iterdir():
        if item.is_file() and (item.suffix in {".lean", ".toml"} or item.name == "lean-toolchain"):
            shutil.copy2(item, destination / item.name)


def _run_lake_build(lake: str, module_dir: Path) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["PATH"] = str(Path(lake).parent) + os.pathsep + environment.get("PATH", "")
    return subprocess.run(
        [lake, "build"],
        cwd=module_dir,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _lean_class(classification: str) -> str:
    names = {
        "execution": ".execution",
        "verification": ".verification",
        "ordinary": ".ordinary",
        "hard_deny": ".hardDeny",
        "unknown": ".unknown",
    }
    try:
        return names[classification]
    except KeyError as exc:
        raise AssertionError(f"unsupported self-host classification in shared fixture: {classification}") from exc


def _shared_policy_vector_source(vectors: dict[str, object]) -> str:
    rows = vectors["classifications"]
    classification_rows = []
    for index, row in enumerate(rows):
        classification_rows.append(
            "  { path := %s, classification := %s, hardDenied := %s }"
            % (json.dumps(row["path"], ensure_ascii=False), _lean_class(row["class"]), str(row["hard_denied"]).lower())
        )
    lines = [
        "import SelfHostPolicy",
        "",
        "def sharedScope : SelfHostScope := {",
        "  repoRoot := 1, gitCommonDir := 2, baseRevision := 3, issueIdentity := 4,",
        "  issueSha256 := 5, runnerSha256 := 6, recipeSha256 := 7, imageId := 8",
        "}",
        "",
        "def sharedClassifications : List ClassifiedPath := [",
        ",\n".join(classification_rows),
        "]",
        "",
    ]
    for index, row in enumerate(rows):
        path_literal = json.dumps(row["path"], ensure_ascii=False)
        lines.append(
            f"theorem vector_class_{index} : pathClassAt sharedClassifications {path_literal} = {_lean_class(row['class'])} := by decide"
        )
        lines.append(
            f"theorem vector_hard_deny_{index} : pathHardDeniedAt sharedClassifications {path_literal} = {str(row['hard_denied']).lower()} := by decide"
        )
        grantable = row["class"] in {"execution", "verification", "ordinary"} and not row["hard_denied"]
        lines.append(
            f"theorem vector_authorization_{index} : selfHostAuthorize {{ scope := sharedScope, paths := [{path_literal}] }} sharedScope sharedClassifications {path_literal} false = {str(grantable).lower()} := by decide"
        )
    lines.append("")
    for index, row in enumerate(vectors["grant_sets"]):
        paths_literal = "[" + ", ".join(json.dumps(path, ensure_ascii=False) for path in row["paths"]) + "]"
        expected = str(row["allowed"]).lower()
        lines.append(
            f"theorem vector_grant_{index} : selfHostGrantAllowed sharedClassifications {paths_literal} = {expected} := by decide"
        )
    lines.append("")
    return "\n".join(lines)


class LeanFormalProjectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lean = _lean_executable()
        if cls.lean is None:
            raise unittest.SkipTest("Lean is not installed; set FACTORY_LEAN to opt in to formal proof tests")
        try:
            lean_version = subprocess.run(
                [cls.lean, "--version"], capture_output=True, text=True, check=True
            ).stdout
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"could not run Lean executable {cls.lean!r}") from exc
        if "Lean (version 4.31.0," not in lean_version:
            raise RuntimeError(f"expected pinned Lean 4.31.0, got: {lean_version.strip()}")
        cls.lake = _lake_executable(cls.lean)
        try:
            lake_version = subprocess.run(
                [cls.lake, "--version"], capture_output=True, text=True, check=True
            ).stdout
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"could not run matching Lake executable {cls.lake!r}") from exc
        if "Lean version 4.31.0" not in lake_version:
            raise RuntimeError(f"expected Lake paired with Lean 4.31.0, got: {lake_version.strip()}")

    def test_default_lake_build_and_axiom_report(self):
        with tempfile.TemporaryDirectory(prefix="factory-formal-project-") as temporary:
            module_dir = Path(temporary) / "formal"
            _formal_copy(module_dir)
            build = _run_lake_build(self.lake, module_dir)
            output = build.stdout + build.stderr
            self.assertEqual(build.returncode, 0, output)
            self.assertIn("Build completed successfully", output)
            self.assertNotIn("warning:", output)
            self.assertNotIn("sorryAx", output)
            axiom_reports = {
                "preview_requires_same_valid_digest": "depends on axioms: [propext]",
                "missing_spec_digest_denies_preview": "depends on axioms: [propext]",
                "missing_current_digest_denies_preview": "depends on axioms: [propext]",
                "acceptance_is_conjunction": "does not depend on any axioms",
                "veto_is_disjunction": "does not depend on any axioms",
                "stop_source_classifies_each_case": "does not depend on any axioms",
                "reviewer_only_mutant_counterexample": "does not depend on any axioms",
                "recovered_graph_pass_requires_fresh_reviewer": "does not depend on any axioms",
                "recovered_graph_pass_requires_all_feedback_cleared": "does not depend on any axioms",
                "recovered_graph_pass_requires_evidence": "does not depend on any axioms",
                "recovered_graph_pass_requires_deterministic_checks": "does not depend on any axioms",
                "graph_block_retains_confirmed_and_unresolved": "does not depend on any axioms",
                "sameReviewBinding_requires_full_record_equality": "does not depend on any axioms",
                "evidence_pointer_requires_current_qualifying_block": "does not depend on any axioms",
                "evidence_pointer_requires_same_review_binding": "does not depend on any axioms",
                "evidence_pointer_requires_valid_private_record": "does not depend on any axioms",
                "retry_requires_approved_matching_inputs": "does not depend on any axioms",
                "retry_context_preserves_review_verdict": "does not depend on any axioms",
                "retry_context_does_not_create_operator_approval": "does not depend on any axioms",
                "retry_context_cannot_clear_reviewer_block": "does not depend on any axioms",
                "retry_pass_requires_resolved_prior_block": "does not depend on any axioms",
                "retry_pass_requires_every_prior_feedback_cleared": "depends on axioms: [propext]",
                "retry_pass_requires_matching_dispositions": "does not depend on any axioms",
                "retry_pass_still_requires_deterministic_checks": "does not depend on any axioms",
                "retry_without_prior_block_keeps_ordinary_acceptance": "does not depend on any axioms",
                "retry_pass_with_resolved_and_cleared_prior_block_is_accepted": "does not depend on any axioms",
                "verify_requires_all_predecessor_approvals": "depends on axioms: [propext]",
                "verify_refuses_missing_predecessor_approval": "does not depend on any axioms",
                "exhausted_attempt_budget_refuses_next_attempt": "does not depend on any axioms",
                "automatic_retry_accepts_fresh_failed_timeout_receipt": "does not depend on any axioms",
                "automatic_retry_requires_matching_receipt_ordinal": "does not depend on any axioms",
                "automatic_retry_requires_latest_persisted_timeout_ordinal": "does not depend on any axioms",
                "automatic_retry_refuses_non_timeout_failure": "does not depend on any axioms",
                "automatic_retry_refuses_exhausted_stage_budget": "does not depend on any axioms",
                "automatic_retry_refuses_zero_attempt_ordinal": "does not depend on any axioms",
                "blocked_digest_cannot_be_passed": "does not depend on any axioms",
                "issue_72_supplemental_review_is_allowed_in_initial_attempt": "does not depend on any axioms",
                "hard_deny_overrides_a_matching_grant": "does not depend on any axioms",
                "unknown_paths_are_not_grantable": "does not depend on any axioms",
                "execution_and_verification_cannot_share_a_grant": "does not depend on any axioms",
                "authorization_requires_exact_scope_and_path": "depends on axioms: [propext]",
                "changed_pinned_scope_is_denied": "depends on axioms: [propext]",
                "cancelled_event_is_rejected": "does not depend on any axioms",
                "Factory.BusinessRules.accepted_amount_within_approved_bounds": "does not depend on any axioms",
                "Factory.BusinessRules.equality_at_limit_is_accepted": "does not depend on any axioms",
                "Factory.BusinessRules.cap_exceeded_is_rejected_and_unchanged": "does not depend on any axioms",
                "Factory.BusinessRules.negative_amount_is_rejected_and_unchanged": "does not depend on any axioms",
                "Factory.BusinessRules.amount_above_domain_is_rejected_and_unchanged": "does not depend on any axioms",
                "Factory.BusinessRules.maximum_above_signed_32bit_is_rejected_and_unchanged": "does not depend on any axioms",
                "Factory.BusinessRules.acceptance_iff_nonnegative_and_at_most_limit": "depends on axioms: [propext]",
                "Factory.BusinessRules.rejection_preserves_ledger_and_total": "depends on axioms: [propext]",
                "Factory.ChangeRisk.pending_clarification_blocks_spec": "does not depend on any axioms",
                "Factory.ChangeRisk.pending_clarification_blocks_progress": "does not depend on any axioms",
                "Factory.ChangeRisk.prior_gates_remain_required_for_spec": "does not depend on any axioms",
                "Factory.ChangeRisk.answer_alone_does_not_approve_high_risk": "does not depend on any axioms",
                "Factory.ChangeRisk.medium_requires_mapped_regression_pass": "does not depend on any axioms",
                "Factory.ChangeRisk.medium_requires_a_complete_regression_mapping": "does not depend on any axioms",
                "Factory.ChangeRisk.high_requires_two_independent_passes": "does not depend on any axioms",
                "Factory.ChangeRisk.high_requires_both_risk_reviews_to_pass": "does not depend on any axioms",
                "Factory.ChangeRisk.high_requires_distinct_risk_reviewers": "does not depend on any axioms",
                "Factory.ChangeRisk.unknown_requires_two_independent_passes": "does not depend on any axioms",
                "Factory.ChangeRisk.high_requires_human_approval": "does not depend on any axioms",
                "Factory.ChangeRisk.high_requires_a_rollback_plan": "does not depend on any axioms",
                "Factory.ChangeRisk.unresolved_coverage_blocks_even_approved_unknown_risk": "does not depend on any axioms",
                "Factory.ChangeRisk.unresolved_coverage_always_blocks_progress": "depends on axioms: [propext]",
                "Factory.ChangeRisk.prior_gates_remain_required_for_progress": "depends on axioms: [propext]",
                "Factory.SymbolReferenceProjection.retained_target_projection_iff_membership": "depends on axioms: [propext]",
                "Factory.SymbolReferenceProjection.none_target_stays_none": "does not depend on any axioms",
                "Factory.SymbolReferenceProjection.omitted_target_is_not_projected": "does not depend on any axioms",
            }
            for theorem, axiom_status in axiom_reports.items():
                self.assertIn(f"'{theorem}' {axiom_status}", output)

            vector_file = module_dir / "SharedPolicyVectors.lean"
            vector_file.write_text(
                _shared_policy_vector_source(json.loads(VECTOR_PATH.read_text(encoding="utf-8"))),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["PATH"] = str(Path(self.lake).parent) + os.pathsep + environment.get("PATH", "")
            vectors = subprocess.run(
                [self.lake, "env", "lean", "-DwarningAsError=true", str(vector_file)],
                cwd=module_dir,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(vectors.returncode, 0, vectors.stdout + vectors.stderr)
            self.assertNotIn("warning:", vectors.stdout + vectors.stderr)

    def test_semantic_mutants_fail_their_unchanged_target_proofs(self):
        cases = (
            (
                "SelfHostPolicy.lean",
                "!(grantContainsClass classifications paths .execution &&\n    grantContainsClass classifications paths .verification)",
                "true",
                "execution_and_verification_cannot_share_a_grant",
            ),
            (
                "SelfHostPolicy.lean",
                "  | .hardDeny | .unknown => false",
                "  | .hardDeny => false\n  | .unknown => true",
                "unknown_paths_are_not_grantable",
            ),
            (
                "SelfHostPolicy.lean",
                "  if hardDenied then false else grantWouldAllow",
                "  grantWouldAllow",
                "hard_deny_overrides_a_matching_grant",
            ),
            (
                "RecipeApproval.lean",
                "decide (approved = current ∧ validRecipeDigest approved = true)",
                "validRecipeDigest approved",
                "preview_requires_same_valid_digest",
            ),
            (
                "ReviewVerdicts.lean",
                "def accepted (reviewerPass checksPass : Bool) : Bool := reviewerPass && checksPass",
                "def accepted (reviewerPass _checksPass : Bool) : Bool := reviewerPass",
                "acceptance_is_conjunction",
            ),
            (
                "ReviewVerdicts.lean",
                "  freshReviewer && allFeedbackCleared && evidencePresent && deterministicChecksPass",
                "  allFeedbackCleared && evidencePresent && deterministicChecksPass",
                "recovered_graph_pass_requires_fresh_reviewer",
            ),
            (
                "ReviewVerdicts.lean",
                "  freshReviewer && allFeedbackCleared && evidencePresent && deterministicChecksPass",
                "  freshReviewer && evidencePresent && deterministicChecksPass",
                "recovered_graph_pass_requires_all_feedback_cleared",
            ),
            (
                "ReviewVerdicts.lean",
                "  freshReviewer && allFeedbackCleared && evidencePresent && deterministicChecksPass",
                "  freshReviewer && allFeedbackCleared && deterministicChecksPass",
                "recovered_graph_pass_requires_evidence",
            ),
            (
                "ReviewVerdicts.lean",
                "  freshReviewer && allFeedbackCleared && evidencePresent && deterministicChecksPass",
                "  freshReviewer && allFeedbackCleared && evidencePresent",
                "recovered_graph_pass_requires_deterministic_checks",
            ),
            (
                "ReviewVerdicts.lean",
                "  | .unresolved => true",
                "  | .unresolved => false",
                "graph_block_retains_confirmed_and_unresolved",
            ),
            (
                "ReviewVerdicts.lean",
                "def sameReviewBinding (recordBinding expected : ReviewBinding) : Prop :=\n  recordBinding = expected",
                "def sameReviewBinding (recordBinding expected : ReviewBinding) : Prop :=\n  recordBinding.candidateDigest = expected.candidateDigest",
                "sameReviewBinding_requires_full_record_equality",
            ),
            (
                "ReviewVerdicts.lean",
                "        (priorBlockResolved resolution && allPriorFeedbackCleared dispositions)))",
                "        allPriorFeedbackCleared dispositions))",
                "retry_pass_requires_resolved_prior_block",
            ),
            (
                "ReviewVerdicts.lean",
                "        (priorBlockResolved resolution && allPriorFeedbackCleared dispositions)))",
                "        priorBlockResolved resolution))",
                "retry_pass_requires_every_prior_feedback_cleared",
            ),
            (
                "ReviewVerdicts.lean",
                "      (dispositionsMatchObligation &&\n",
                "      (true &&\n",
                "retry_pass_requires_matching_dispositions",
            ),
            (
                "StageGate.lean",
                "  required.all (fun stage => stageMember passed stage)",
                "  (required.take 5).all (fun stage => stageMember passed stage)",
                "verify_requires_all_predecessor_approvals",
            ),
            (
                "StageGate.lean",
                "  decide (attempts < MAX_STAGE_ATTEMPTS)",
                "  decide (attempts ≤ MAX_STAGE_ATTEMPTS)",
                "exhausted_attempt_budget_refuses_next_attempt",
            ),
            (
                "StageGate.lean",
                "      decide (context.expectedAttempt = context.latestPersistedAttempt) &&\n",
                "",
                "automatic_retry_requires_latest_persisted_timeout_ordinal",
            ),
            (
                "StageGate.lean",
                "  !blockedDigest blockedDigests digest",
                "  true",
                "blocked_digest_cannot_be_passed",
            ),
            (
                "StageGate.lean",
                "  context.additionalEvidenceValidated &&\n  context.newIndependentSession",
                "  false &&\n  context.newIndependentSession",
                "issue_72_supplemental_review_is_allowed_in_initial_attempt",
            ),
                (
                    "ChangeRisk.lean",
                    "  input.priorGatesPass && !input.clarificationPending",
                    "  input.priorGatesPass && true",
                    "Factory.ChangeRisk.pending_clarification_blocks_spec",
                ),
                (
                    "ChangeRisk.lean",
                    "  input.priorGatesPass && !input.clarificationPending",
                    "  !input.clarificationPending",
                    "Factory.ChangeRisk.prior_gates_remain_required_for_spec",
                ),
                (
                    "ChangeRisk.lean",
                    "  !input.clarificationPending &&\n  input.coverageResolved &&",
                    "  true &&\n  input.coverageResolved &&",
                    "Factory.ChangeRisk.pending_clarification_blocks_progress",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.regressionMappingComplete && input.mappedRegressionPassed",
                    "      input.regressionMappingComplete",
                    "Factory.ChangeRisk.medium_requires_mapped_regression_pass",
                ),
                (
                    "ChangeRisk.lean",
                    "  input.coverageResolved &&",
                    "  true &&",
                    "Factory.ChangeRisk.unresolved_coverage_blocks_even_approved_unknown_risk",
                ),
                (
                    "ChangeRisk.lean",
                    "  input.priorGatesPass &&\n  !input.clarificationPending &&\n  input.coverageResolved &&",
                    "  true &&\n  !input.clarificationPending &&\n  input.coverageResolved &&",
                    "Factory.ChangeRisk.prior_gates_remain_required_for_progress",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.regressionMappingComplete && input.mappedRegressionPassed",
                    "      input.mappedRegressionPassed",
                    "Factory.ChangeRisk.medium_requires_a_complete_regression_mapping",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.firstRiskReviewPassed &&\n      input.secondRiskReviewPassed &&",
                    "      input.secondRiskReviewPassed &&",
                    "Factory.ChangeRisk.high_requires_both_risk_reviews_to_pass",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.riskReviewersIndependent &&\n      input.humanApproved &&",
                    "      true &&\n      input.humanApproved &&",
                    "Factory.ChangeRisk.high_requires_distinct_risk_reviewers",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.firstRiskReviewPassed &&\n      input.secondRiskReviewPassed &&\n      input.riskReviewersIndependent &&\n      input.humanApproved &&\n      input.rollbackPlanPresent",
                    "      input.firstRiskReviewPassed &&\n      input.riskReviewersIndependent &&\n      input.humanApproved &&\n      input.rollbackPlanPresent",
                    "Factory.ChangeRisk.high_requires_two_independent_passes",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.riskReviewersIndependent &&\n      input.humanApproved &&\n      input.rollbackPlanPresent",
                    "      input.riskReviewersIndependent &&\n      input.rollbackPlanPresent",
                    "Factory.ChangeRisk.answer_alone_does_not_approve_high_risk",
                ),
                (
                    "ChangeRisk.lean",
                    "      input.humanApproved &&\n      input.rollbackPlanPresent",
                    "      input.humanApproved &&\n      true",
                    "Factory.ChangeRisk.high_requires_a_rollback_plan",
                ),
                (
                    "StageGate.lean",
                    "  | some symbolId => if retainedIds.contains symbolId then some symbolId else none",
                    "  | some symbolId => some symbolId",
                    "Factory.SymbolReferenceProjection.retained_target_projection_iff_membership",
                ),
        )
        for filename, original, mutant, theorem in cases:
            with self.subTest(mutant=theorem), tempfile.TemporaryDirectory(
                prefix="factory-formal-mutant-"
            ) as temporary:
                module_dir = Path(temporary) / "formal"
                _formal_copy(module_dir)
                path = module_dir / filename
                source = path.read_text(encoding="utf-8")
                self.assertEqual(source.count(original), 1, f"mutation anchor drifted in {filename}")
                path.write_text(source.replace(original, mutant, 1), encoding="utf-8")

                result = _run_lake_build(self.lake, module_dir)
                diagnostic = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, diagnostic)
                self.assertIn(f"'{theorem}'", diagnostic, diagnostic)
                self.assertTrue(
                    any(
                        marker in diagnostic
                        for marker in (
                            "unsolved goals",
                            "Tactic `rfl` failed",
                            "Tactic `decide` proved",
                            "Tactic `cases` failed",
                            "Not a definitional equality",
                            "Type mismatch",
                        )
                    ),
                    diagnostic,
                )
                for syntax_or_environment_error in (
                    "unexpected token",
                    "Unknown constant",
                    "unknown module",
                    "failed to synthesize",
                ):
                    self.assertNotIn(syntax_or_environment_error, diagnostic)

    def test_changed_business_rule_comparator_breaks_unchanged_cap_exceed_proof(self):
        with tempfile.TemporaryDirectory(prefix="factory-business-rules-lean-mutant-") as temporary:
            module_dir = Path(temporary) / "formal"
            _formal_copy(module_dir)
            path = module_dir / "BusinessRules.lean"
            source = path.read_text(encoding="utf-8")
            self.assertEqual(source.count(BUSINESS_RULES_MUTATION), 1)
            path.write_text(
                source.replace(BUSINESS_RULES_MUTATION, BUSINESS_RULES_MUTANT, 1),
                encoding="utf-8",
            )

            build = _run_lake_build(self.lake, module_dir)
            diagnostic = build.stdout + build.stderr
            self.assertNotEqual(build.returncode, 0, diagnostic)
            self.assertIn("cap_exceeded_is_rejected_and_unchanged", diagnostic)


if __name__ == "__main__":
    unittest.main()
