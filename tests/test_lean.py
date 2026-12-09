"""Lean proof and representative runtime checks for acceptance condition F11."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
MODEL_MUTATION = "  | .cancelled, .ship => .rejected\n"
MUTANT_BRANCH = "  | .cancelled, .ship => .accepted .shipped\n"
RUNTIME_GUARD = "    if state is OrderState.CANCELLED:\n        return False, state\n"
RUNTIME_MUTANT_GUARD = (
    "    if state is OrderState.CANCELLED:\n"
    "        if event is OrderEvent.SHIP:\n"
    "            return True, OrderState.SHIPPED\n"
    "        return False, state\n"
)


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


if __name__ == "__main__":
    unittest.main()
