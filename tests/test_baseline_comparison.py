import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import branch, preview, risk, sources, workflow
from factory.cli import _safe_status
from factory.sources import Repository
from factory.state import STAGES, StateError
from factory.workflow import Factory


IMAGE_ID = "sha256:" + "a" * 64
RUN_ID = "a" * 32


def _recipe():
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
        "health_path": "/README.md",
        "checks": [
            {
                "id": "both-pass",
                "category": "static",
                "description": "Compare a check that passes on both snapshots.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "compare",
            },
            {
                "id": "both-fail",
                "category": "acceptance",
                "description": "Compare a check that fails on both snapshots.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "compare",
            },
            {
                "id": "baseline-only-pass",
                "category": "acceptance",
                "description": "Compare a check that only passes on the base.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "compare",
            },
            {
                "id": "candidate-only-pass",
                "category": "red_team",
                "description": "Compare a check that only passes on the candidate.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "compare",
            },
            {
                "id": "comparison-absent",
                "category": "static",
                "description": "Leave baseline comparison unselected.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
            },
            {
                "id": "not-applicable",
                "category": "acceptance",
                "description": "Mark a new-file-only check not applicable to the base.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "not_applicable",
            },
            {
                "id": "mapped-regression",
                "category": "acceptance",
                "description": "Rerun both candidate HTML paths as a regression check.",
                "argv": ["python3", "-I", "-B", "-c", "pass"],
                "baseline_mode": "compare",
                "regression_paths": ["added.html", "index.html"],
            },
        ],
    }


class _Agents:
    def __init__(self):
        self.calls = 0

    def respond(self, stage, role, instructions, data, schema):
        self.calls += 1
        return (
            {
                "verdict": "PASS",
                "evidence": ["Synthetic reviewer independently returned PASS."],
                "reason_code": "none",
                "feedback_ids": [],
            },
            {"session_id": f"baseline-fixture-{self.calls}"},
        )


class _Deployment:
    instances = []
    candidate_results = {}
    baseline_results = {}
    fail_baseline_startup = False

    def __init__(self, snapshot, recipe_value):
        self.snapshot = Path(snapshot)
        self.recipe = recipe_value
        self.side = "candidate" if (self.snapshot / "added.html").exists() else "baseline"
        self.health = {"status": "healthy", "image_id": IMAGE_ID}
        self.cleanup_status = {"status": "not_started"}
        self.manifest = workflow._snapshot_manifest(self.snapshot)
        self.contents = {
            name: (self.snapshot / name).read_text(encoding="utf-8")
            if (self.snapshot / name).is_file()
            else None
            for name in ("index.html", "README.md", "added.html")
        }
        self.entered = False
        self.closed = False
        self.instances.append(self)

    def __enter__(self):
        if self.side == "baseline" and self.fail_baseline_startup:
            self.cleanup_status = {"status": "removed"}
            self.closed = True
            raise preview.PreviewError("synthetic startup detail must not be persisted")
        self.entered = True
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.closed = True
        return False

    def run_checks(self):
        outcomes = self.candidate_results if self.side == "candidate" else self.baseline_results
        return [
            {
                "id": item["id"],
                "category": item["category"],
                "passed": outcomes[item["id"]],
            }
            for item in self.recipe["checks"]
        ]

    def run_regression_checks(self, check_ids):
        outcomes = self.candidate_results
        return [
            {
                "id": check_id,
                "passed": outcomes[check_id],
                "exit_code": 0 if outcomes[check_id] else 1,
                "timed_out": False,
            }
            for check_id in check_ids
        ]


class BaselineComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot_root = self.root / "snapshots"
        snapshot_root_patch = patch(
            "factory.workflow._default_snapshot_root", return_value=self.snapshot_root
        )
        snapshot_root_patch.start()
        self.addCleanup(snapshot_root_patch.stop)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Baseline Fixture")
        self.git("config", "user.email", "baseline@example.invalid")
        (self.repo_root / "index.html").write_text("base-index\n", encoding="utf-8")
        (self.repo_root / "README.md").write_text("pinned readme\n", encoding="utf-8")
        self.git("add", "index.html", "README.md")
        self.git("commit", "-m", "base fixture")
        self.repo = Repository(self.repo_root)
        self.base = self.repo.revision
        self.recipe = _recipe()
        self.candidate_outcomes = {
            "both-pass": True,
            "both-fail": False,
            "baseline-only-pass": False,
            "candidate-only-pass": True,
            "comparison-absent": False,
            "not-applicable": False,
            "mapped-regression": True,
        }
        self.baseline_outcomes = {
            "both-pass": True,
            "both-fail": False,
            "baseline-only-pass": True,
            "candidate-only-pass": False,
            "mapped-regression": True,
        }
        _Deployment.instances = []
        _Deployment.candidate_results = self.candidate_outcomes
        _Deployment.baseline_results = self.baseline_outcomes
        _Deployment.fail_baseline_startup = False
        self.factory = Factory(self.repo, _Agents(), self.recipe)
        # These checks focus on exact baseline/candidate comparison behavior.
        # Preview authorization has dedicated coverage in runtime-auth tests.
        self.factory._preview_authentication = lambda *_args, **_kwargs: True

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "strict").strip()

    def _approved_spec(self):
        acceptance_check_ids = sorted(
            item["id"]
            for item in self.factory.recipe["checks"]
            if item["category"] == "acceptance"
        )
        return {
            "criteria": [
                {
                    "id": "AC-001",
                    "requirement_id": "REQ-001",
                    "check_ids": acceptance_check_ids,
                }
            ],
            "configured_acceptance_check_ids": acceptance_check_ids,
            "recipe_digest": self.factory.recipe_digest,
            "acceptance_mapping_status": "evaluated",
        }

    @staticmethod
    def _requirements_artifact():
        return {
            "summary": "Synthetic baseline comparison requirement.",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "Compare the configured acceptance checks.",
                    "source": "issue",
                    "evidence_paths": [],
                }
            ],
            "open_questions": [],
        }

    def _candidate(self, run_id=RUN_ID):
        edits = [
            {"path": "index.html", "content": "candidate-index\n"},
            {"path": "added.html", "content": "candidate-only-file\n"},
        ]
        branch_result = branch.create_review_branch(self.repo, self.base, run_id, edits)
        candidate_parent = self.factory._snapshot_parent(run_id)
        candidate_snapshot = branch.export_snapshot(
            self.repo, branch_result, candidate_parent / "candidate"
        )
        manifest = workflow._snapshot_manifest(candidate_snapshot)
        recipe = preview.normalize_recipe(self.recipe)
        pinned = {
            "branch": branch_result["branch"],
            "commit": branch_result["commit"],
            "revision": branch_result["revision"],
            "tree": branch_result["tree"],
            "edited_files": branch_result["edits"],
            "deleted_paths": branch_result["deleted_paths"],
            "snapshot_path": str(candidate_snapshot),
            "snapshot_manifest": manifest,
            "snapshot_digest": workflow._canonical_digest(manifest),
            "recipe": recipe,
            "recipe_digest": workflow._canonical_digest(recipe),
            "health": {"status": "healthy", "image_id": IMAGE_ID},
            "host_proxy": {"status": "loopback_bind_checked"},
        }
        _analysis, _graph, implementation = self._risk_chain(
            edits, pinned["recipe_digest"]
        )
        change_risk = implementation["change_risk"]
        pinned["change_risk_digest"] = risk.change_risk_digest(change_risk)
        pinned["regression_check_ids"] = risk.required_regression_check_ids(
            recipe, change_risk
        )
        return run_id, edits, branch_result, candidate_snapshot, pinned

    def _risk_chain(self, edits, recipe_digest):
        analysis = sources.analyze(self.repo, self.base)
        graph = sources.build_graph(analysis)
        graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        graph_digest = workflow._canonical_digest(graph)
        edit_digest = workflow._canonical_digest(edits)
        change_risk = risk.assess_change_risk(
            graph,
            analysis,
            edits,
            repo=self.repo,
            base_revision=self.base,
            graph_digest=graph_digest,
            edit_digest=edit_digest,
            recipe_digest=recipe_digest,
        )
        implementation = {
            "summary": "Synthetic candidate for baseline comparison.",
            "base_revision": self.base,
            "graph_digest": graph_digest,
            "edit_digest": edit_digest,
            "recipe_digest": recipe_digest,
            "change_risk": change_risk,
            "edits": edits,
            "validation": [],
        }
        return analysis, graph, implementation

    def _verify_state(self, run_id, pinned, edits):
        analysis, graph, implementation = self._risk_chain(
            edits, pinned["recipe_digest"]
        )
        return {
            "run_id": run_id,
            "revision": self.base,
            "stages": {
                "analyze": {"artifact": analysis},
                "graph": {"artifact": graph},
                # Verification always follows requirements; this fixture is a
                # legacy no-business-rule chain, so the artifact is empty.
                "requirements": {"artifact": self._requirements_artifact()},
                "implement": {"artifact": implementation},
                "preview": {"artifact": pinned},
                "spec": {"artifact": self._approved_spec()},
            },
        }

    def test_recipe_modes_are_explicit_and_legacy_recipes_remain_unchanged(self):
        normalized = preview.normalize_recipe(self.recipe)
        self.assertNotIn("baseline_mode", normalized["checks"][4])
        self.assertEqual(normalized["checks"][0]["baseline_mode"], "compare")
        self.assertEqual(normalized["checks"][5]["baseline_mode"], "not_applicable")

        for bad in (None, True, [], "unknown"):
            candidate = json.loads(json.dumps(self.recipe))
            candidate["checks"][0]["baseline_mode"] = bad
            with self.subTest(bad=bad), self.assertRaises(preview.PreviewError):
                preview.normalize_recipe(candidate)

        legacy = json.loads(json.dumps(self.recipe))
        for check in legacy["checks"]:
            check.pop("baseline_mode", None)
        legacy = preview.normalize_recipe(legacy)
        results = [
            {"id": item["id"], "passed": True}
            for item in legacy["checks"]
        ]
        evidence = self.factory._baseline_comparison(
            {"revision": "not-a-new-baseline-pin"},
            {},
            legacy,
            "legacy-recipe-digest",
            "legacy-image-metadata",
            results,
        )
        self.assertEqual(evidence["status"], "not_requested")
        self.assertEqual(
            {item["status"] for item in evidence["checks"]}, {"comparison_absent"}
        )

    def test_verify_compares_exact_git_snapshots_and_reports_all_outcomes(self):
        run_id, edits, branch_result, candidate_snapshot, pinned = self._candidate()
        self.assertEqual(branch_result["revision"], self.base)
        candidate_commit = branch_result["commit"]

        (self.repo_root / "index.html").write_text("advanced-head-index\n", encoding="utf-8")
        self.git("add", "index.html")
        self.git("commit", "-m", "advance head after candidate approval")
        (self.repo_root / "index.html").write_text("dirty-worktree-index\n", encoding="utf-8")
        (self.repo_root / "README.md").write_text("dirty-worktree-readme\n", encoding="utf-8")
        head_before = self.git_text("rev-parse", "HEAD")
        worktree_before = self.git("status", "--porcelain=v1", "-z").stdout

        with patch("factory.workflow.preview.deployment", _Deployment):
            artifact = self.factory._verify(self._verify_state(run_id, pinned, edits))

        comparison = artifact["baseline_comparison"]
        by_id = {item["id"]: item for item in comparison["checks"]}
        self.assertEqual(comparison["status"], "compared")
        self.assertEqual(comparison["base_revision"], self.base)
        self.assertEqual(comparison["candidate_commit"], candidate_commit)
        self.assertEqual(comparison["candidate_snapshot_digest"], pinned["snapshot_digest"])
        self.assertEqual(comparison["recipe_digest"], pinned["recipe_digest"])
        self.assertEqual(comparison["image_id"], IMAGE_ID)
        self.assertEqual(by_id["both-pass"]["status"], "both_passed")
        self.assertEqual(by_id["both-fail"]["status"], "both_failed")
        self.assertEqual(by_id["baseline-only-pass"]["status"], "baseline_only_pass")
        self.assertEqual(by_id["candidate-only-pass"]["status"], "candidate_only_pass")
        self.assertEqual(by_id["comparison-absent"]["status"], "comparison_absent")
        self.assertEqual(by_id["not-applicable"]["status"], "not_applicable")

        candidate_runtime, baseline_runtime = [item.recipe for item in _Deployment.instances]
        self.assertEqual(candidate_runtime["image"], baseline_runtime["image"])
        self.assertEqual(candidate_runtime["image"], IMAGE_ID)
        self.assertEqual(
            {k: v for k, v in candidate_runtime.items() if k not in {"checks", "repository_test"}},
            {k: v for k, v in baseline_runtime.items() if k not in {"checks", "repository_test"}},
        )
        selected = [item for item in candidate_runtime["checks"] if item.get("baseline_mode") == "compare"]
        self.assertEqual(baseline_runtime["checks"], selected)
        self.assertEqual(
            comparison["baseline_runtime_recipe_sha256"],
            workflow._canonical_digest(baseline_runtime),
        )
        self.assertEqual(
            comparison["candidate_runtime_recipe_sha256"],
            workflow._canonical_digest(candidate_runtime),
        )

        base_deployment, candidate_deployment = _Deployment.instances[1], _Deployment.instances[0]
        self.assertEqual(base_deployment.contents["index.html"], "base-index\n")
        self.assertIsNone(base_deployment.contents["added.html"])
        self.assertEqual(candidate_deployment.contents["index.html"], "candidate-index\n")
        self.assertEqual(candidate_deployment.contents["added.html"], "candidate-only-file\n")
        self.assertEqual(candidate_deployment.manifest, pinned["snapshot_manifest"])
        self.assertEqual(
            comparison["snapshot_digest"],
            workflow._canonical_digest(base_deployment.manifest),
        )
        self.assertTrue(all(item.closed for item in _Deployment.instances))
        self.assertEqual(self.git_text("rev-parse", "HEAD"), head_before)
        self.assertEqual(self.git("status", "--porcelain=v1", "-z").stdout, worktree_before)
        self.assertEqual((self.repo_root / "index.html").read_text(), "dirty-worktree-index\n")
        self.assertEqual((self.repo_root / "README.md").read_text(), "dirty-worktree-readme\n")

        verification_state = self._verify_state(run_id, pinned, edits)
        checks, _coverage = self.factory._check_coverage(
            {"criteria": []},
            self.factory.recipe,
            artifact["checks"],
            baseline_comparison=comparison,
        )
        passed = self.factory._stage_checks(
            "verify", {**artifact, "deterministic_checks": checks}, verification_state
        )
        self.assertTrue(
            self.factory._valid_baseline_comparison(
                comparison,
                self.base,
                pinned,
                self.factory.recipe,
                self.factory.recipe_digest,
                IMAGE_ID,
                artifact["checks"],
            )
        )
        self.assertTrue(next(item for item in passed if item["id"] == "test:candidate-only-pass")["passed"])
        summary = workflow._review_summary("verify", artifact)
        self.assertEqual(summary["baseline_comparison"]["checks"], comparison["checks"])
        safe_status = _safe_status({"checks": {"verify": checks}})
        projected = next(item for item in safe_status["checks"]["verify"] if item.get("id") == "test:baseline-only-pass")
        self.assertEqual(projected["comparison_status"], "baseline_only_pass")
        self.assertEqual(projected["baseline_passed"], True)
        self.assertNotIn("stdout", json.dumps(safe_status))

    def test_a_designated_check_outside_the_comparison_does_not_stop_verification(self):
        self.recipe = dict(self.recipe, repository_test={"check_id": "comparison-absent"})
        self.factory = Factory(self.repo, _Agents(), self.recipe)
        self.factory._preview_authentication = lambda *_args, **_kwargs: True
        self.test_verify_compares_exact_git_snapshots_and_reports_all_outcomes()

    def test_baseline_startup_error_is_unknown_and_does_not_veto_candidate(self):
        run_id, edits, _branch_result, _snapshot, pinned = self._candidate()
        _Deployment.fail_baseline_startup = True
        with patch("factory.workflow.preview.deployment", _Deployment):
            artifact = self.factory._verify(self._verify_state(run_id, pinned, edits))
        comparison = artifact["baseline_comparison"]
        self.assertEqual(comparison["status"], "unavailable")
        self.assertEqual(comparison["unavailable_reason"], "startup_unavailable")
        baseline = next(item for item in _Deployment.instances if item.side == "baseline")
        self.assertEqual(
            comparison["snapshot_digest"],
            workflow._canonical_digest(baseline.manifest),
        )
        self.assertTrue(all(item["status"] == "comparison_unknown" for item in comparison["checks"] if item["mode"] == "compare"))
        self.assertTrue(all(item["passed"] is True for item in artifact["checks"] if item["id"] == "both-pass"))
        verification_state = self._verify_state(run_id, pinned, edits)
        checks, _coverage = self.factory._check_coverage(
            {"criteria": []}, self.factory.recipe, artifact["checks"], comparison
        )
        self.assertTrue(
            self.factory._valid_baseline_comparison(
                comparison,
                self.base,
                pinned,
                self.factory.recipe,
                self.factory.recipe_digest,
                IMAGE_ID,
                artifact["checks"],
            )
        )
        serialized = json.dumps(artifact, ensure_ascii=False)
        self.assertNotIn("synthetic startup detail", serialized)

    def test_candidate_failure_blocks_even_when_base_fails_and_reviewer_passes(self):
        run_id = self.factory.store.create(self.base)
        issue = {
            "number": 56,
            "title": "Synthetic baseline issue",
            "body": "Compare the approved candidate with its fixed base.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/56",
            "repository": "example/repo",
        }
        self.factory.store.bind_issue(run_id, issue)
        _actual_run_id, edits, _branch_result, _snapshot, pinned = self._candidate(run_id)
        analysis, graph, implementation = self._risk_chain(
            edits, pinned["recipe_digest"]
        )
        seed_artifacts = {
            "analyze": analysis,
            "graph": graph,
            "requirements": self._requirements_artifact(),
            "spec": self._approved_spec(),
            "implement": implementation,
            "preview": pinned,
        }
        for stage in STAGES[:6]:
            self.factory.store.run_stage(
                run_id,
                stage,
                lambda _state, artifact=seed_artifacts[stage]: artifact,
                lambda _artifact, _state, stage=stage: {
                    "verdict": "PASS",
                    "session_id": f"seed-{stage}",
                    "evidence": ["Synthetic prerequisite seed."],
                    "checks": [],
                },
            )
        _Deployment.candidate_results["both-fail"] = False
        _Deployment.baseline_results["both-fail"] = False
        with patch("factory.workflow.preview.deployment", _Deployment):
            with self.assertRaisesRegex(StateError, "verify blocked by review"):
                self.factory.run_stage(run_id, "verify")
        state = self.factory.store.load(run_id)
        self.assertEqual(state["reviews"]["verify"]["verdict"], "BLOCK")
        self.assertEqual(state["reviews"]["verify"]["reason_code"], "failed_check")
        failed = next(item for item in state["checks"]["verify"] if item["id"] == "test:both-fail")
        self.assertFalse(failed["passed"])
        self.assertEqual(failed["comparison_status"], "both_failed")
        self.assertEqual(failed["baseline_base_revision"], self.base)
        self.assertEqual(failed["baseline_candidate_commit"], pinned["commit"])
        status = _safe_status(self.factory.status(run_id))
        safe_failed = next(item for item in status["checks"]["verify"] if item["id"] == "test:both-fail")
        self.assertEqual(safe_failed["comparison_status"], "both_failed")
        self.assertEqual(safe_failed["comparison_image_id"], IMAGE_ID)
        self.assertEqual(safe_failed["baseline_recipe_digest"], pinned["recipe_digest"])
        self.assertEqual(
            safe_failed["candidate_snapshot_digest"], pinned["snapshot_digest"]
        )
        baseline = next(item for item in _Deployment.instances if item.side == "baseline")
        self.assertEqual(
            safe_failed["baseline_snapshot_digest"],
            workflow._canonical_digest(baseline.manifest),
        )
        self.assertEqual(status["stages"]["verify"]["review"]["verdict"], "BLOCK")

        self.candidate_outcomes.update({identifier: True for identifier in self.candidate_outcomes})
        self.baseline_outcomes.update({identifier: True for identifier in self.baseline_outcomes})
        self.baseline_outcomes["both-fail"] = False
        with patch("factory.workflow.preview.deployment", _Deployment):
            self.factory.run_stage(
                run_id,
                "verify",
                retry_reason="review_feedback_applied",
            )
        passed_state = self.factory.store.load(run_id)
        self.assertEqual(passed_state["reviews"]["verify"]["verdict"], "PASS")
        self.assertEqual(passed_state["stages"]["verify"]["status"], "passed")
        comparison = passed_state["stages"]["verify"]["artifact"]["baseline_comparison"]
        self.assertEqual(
            next(item for item in comparison["checks"] if item["id"] == "both-fail")["status"],
            "candidate_only_pass",
        )


if __name__ == "__main__":
    unittest.main()
