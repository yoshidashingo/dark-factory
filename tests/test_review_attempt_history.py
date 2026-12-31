from __future__ import annotations

import contextlib
import copy
import io
import json
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents, cli, risk, self_host, sources, state, workflow
from factory.state import StateError


REVISION = "34948b27973c53967d5029e033996daebd73a3c1"
ISSUE_BODY = "ISSUE_BODY_SENTINEL_58"
REVIEW_TEXT = "REVIEW_TEXT_SENTINEL_58"
RAW_CAUSE = "RAW_CAUSE_SENTINEL_58"
STATUS_FIELDS = (
    "reviewer_verdict",
    "checks_verdict",
    "stop_source",
    "reason_code",
    "feedback_ids",
    "failed_check_ids",
)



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

class ReviewAgents:
    def __init__(self, rows: list[tuple[str, str, list[str]]]):
        self.rows = iter(rows)
        self.calls = 0

    def respond(self, stage, role, instructions, data, schema):
        if (stage, role) != ("analyze", "reviewer"):
            raise AssertionError(f"unexpected agent call: {stage}/{role}")
        verdict, reason_code, feedback_ids = next(self.rows)
        self.calls += 1
        response = {
            "verdict": verdict,
            "evidence": [REVIEW_TEXT],
            "reason_code": reason_code,
            "feedback_ids": feedback_ids,
        }
        if "prior_block_resolution" in schema.get("properties", {}):
            response["prior_block_resolution"] = _prior_block_resolution(data, verdict)
        return (
            response,
            {
                "session_id": f"review-{self.calls}",
                "requested_model": "codex-default",
                "requested_effort": "max",
            },
        )


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def make_factory(rows: list[tuple[str, str, list[str]]]):
    temporary = tempfile.TemporaryDirectory(prefix="factory-review-history-")
    repository = Path(temporary.name) / "repo"
    repository.mkdir()
    git(repository, "init", "-q")
    git(repository, "config", "user.email", "fixture@example.invalid")
    git(repository, "config", "user.name", "Review History Fixture")
    (repository / "README.md").write_text("fixture\n", encoding="utf-8")
    git(repository, "add", "README.md")
    git(repository, "commit", "-qm", "fixture")

    factory = workflow.Factory(workflow.Repository(repository), ReviewAgents(rows))
    run_id = factory.new_run()
    factory.store.bind_issue(
        run_id,
        {
            "number": 58,
            "title": "review history fixture",
            "body": ISSUE_BODY,
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/58",
        },
    )
    return temporary, factory, run_id


def review_analyze(
    factory: workflow.Factory,
    run_id: str,
    *,
    fail_paths: bool = False,
    retry_reason: str | None = None,
):
    before = factory.store.load(run_id)
    artifact = factory._produce(run_id, "analyze", before)
    if fail_paths:
        artifact["path_validation"].update(
            valid=False,
            violations=[{"path": "fixture", "reason": "unsafe"}],
        )
    try:
        factory.store.run_stage(
            run_id,
            "analyze",
            lambda _state: artifact,
            lambda value, saved: factory._review("analyze", value, saved, run_id),
            retry_reason=retry_reason,
        )
    except StateError as exc:
        if "blocked by review" not in str(exc):
            raise
    else:
        raise AssertionError("fixture was expected to be blocked")
    return factory.status(run_id), factory.store.load(run_id)


def check_ids(value):
    return isinstance(value, list) and len(value) <= state.MAX_REVIEW_CHECK_IDS and all(
        isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}", item)
        for item in value
    )


def requirements_block_status(status):
    result = copy.deepcopy(status)
    blocked = copy.deepcopy(result["stages"]["analyze"])
    blocked["review"]["reason_code"] = "requirement_mismatch"
    blocked["history"][-1]["reason_code"] = "requirement_mismatch"
    result["stages"]["analyze"] = {
        "status": "passed",
        "attempts": 1,
        "review": None,
        "history": [],
    }
    result["stages"]["graph"] = {
        "status": "passed",
        "attempts": 1,
        "review": None,
        "history": [],
    }
    result["stages"]["requirements"] = blocked
    result["checks"]["requirements"] = copy.deepcopy(result["checks"]["analyze"])
    result["stop_gate"] = {
        "stage": "requirements",
        "status": "blocked",
        "reason": "review_blocked",
    }
    return result


def spec_diagnostic_status(
    status,
    *,
    missing_ids=("REQ-008", "REQ-009"),
    mapping="passed",
    reviewer_only=False,
):
    """Build a bounded spec-block status using fields projected by Factory.status."""
    result = copy.deepcopy(status)
    check_rows = [
        {"id": "stable_requirement_ids", "passed": True},
        {"id": "acceptance_test_mapping", "passed": mapping == "passed"},
        {"id": "coverage:REQ-007", "passed": True},
        {"id": "coverage:REQ-008", "passed": "REQ-008" not in missing_ids},
        {"id": "coverage:REQ-009", "passed": "REQ-009" not in missing_ids},
    ]
    check_ids = [item["id"] for item in check_rows]
    failed_ids = [item["id"] for item in check_rows if item["passed"] is False]
    failed_coverage = [item for item in failed_ids if item.startswith("coverage:REQ-")]
    reason_code = (
        "missing_acceptance_mapping"
        if "acceptance_test_mapping" in failed_ids
        else "requirement_mismatch"
        if failed_coverage
        else "other"
    )
    review = {
        "verdict": "BLOCK",
        "session_id": "fixture-spec-review",
        "reviewer_verdict": "BLOCK" if reviewer_only else "PASS",
        "checks_verdict": "BLOCK" if failed_ids else "PASS",
        "stop_source": (
            "both" if reviewer_only and failed_ids else
            "reviewer_only" if reviewer_only else
            "deterministic_only" if failed_ids else "none"
        ),
        "reason_code": reason_code if failed_ids else ("other" if reviewer_only else "none"),
        "feedback_ids": [] if reviewer_only else failed_ids,
        "feedback_status": "unidentified" if reviewer_only else "identified",
    }
    if not reviewer_only and not failed_ids:
        raise ValueError("fixture must represent a blocked spec")
    if reviewer_only and not failed_ids and not missing_ids and mapping != "passed":
        raise ValueError("reviewer-only fixture mapping check must pass")
    history_entry = {
        "attempt": 1,
        "status": "blocked",
        "reviewer_verdict": review["reviewer_verdict"],
        "checks_verdict": review["checks_verdict"],
        "stop_source": review["stop_source"],
        "reason_code": review["reason_code"],
        "feedback_ids": [] if reviewer_only or not failed_ids else [],
        "failed_check_ids": failed_ids,
        "emitted_check_ids": check_ids,
    }
    for stage in ("analyze", "graph", "requirements"):
        result["stages"][stage] = {
            "status": "passed",
            "attempts": 1,
            "review": None,
            "history": [],
        }
    result["stages"]["spec"] = {
        "status": "blocked",
        "attempts": 1,
        "review": review,
        "history": [history_entry],
    }
    result["checks"]["spec"] = check_rows
    result["stop_gate"] = {
        "stage": "spec",
        "status": "blocked",
        "reason": "spec_review_blocked",
    }
    result["spec_diagnostics"] = {
        "missing_requirement_ids": list(missing_ids),
        "acceptance_test_mapping": mapping,
    }
    return result


def spec_repair_status(status, *, attempts=1):
    """Build current and historical repair rows with distinct attempt bindings."""
    result = spec_diagnostic_status(
        status,
        missing_ids=(),
        mapping="passed",
        reviewer_only=True,
    )
    spec_stage = result["stages"]["spec"]
    spec_stage["review"]["reason_code"] = "requirement_mismatch"
    base_history = spec_stage["history"][-1]
    current_context = {
        "attempt": attempts,
        "artifact_sha256": "a" * 64,
        "review_sha256": "e" * 64,
        "recipe_digest": "b" * 64,
        "plan_sha256": "c" * 64,
        "projection_sha256": "d" * 64,
        "findings": [
            {
                "requirement_id": "REQ-007",
                "criterion_id": None,
                "check_id": None,
                "gap_kind": "missing_scenario",
                "mapped_check_ids": [],
            },
            {
                "requirement_id": "REQ-008",
                "criterion_id": "AC-002",
                "check_id": None,
                "gap_kind": "precondition_mismatch",
                "mapped_check_ids": ["ui-snapshot"],
            },
            {
                "requirement_id": "REQ-009",
                "criterion_id": "AC-003",
                "check_id": "api-smoke",
                "gap_kind": "check_observation_mismatch",
                "mapped_check_ids": ["api-smoke", "visual-check"],
            },
        ],
    }
    history = []
    for attempt in range(1, attempts + 1):
        row = {**copy.deepcopy(base_history), "attempt": attempt}
        row["reason_code"] = "requirement_mismatch"
        if attempt == attempts:
            context = copy.deepcopy(current_context)
        else:
            context = copy.deepcopy(current_context)
            context["attempt"] = attempt
            context["artifact_sha256"] = str(attempt) * 64
            context["review_sha256"] = str(attempt + 1) * 64
            context["recipe_digest"] = str(attempt + 2) * 64
            context["plan_sha256"] = str(attempt + 3) * 64
            context["projection_sha256"] = str(attempt + 4) * 64
            context["findings"][0]["requirement_id"] = "REQ-007"
        row["spec_repair"] = context
        history.append(row)
    spec_stage["attempts"] = attempts
    spec_stage["history"] = history
    result["acceptance_mapping"] = {
        "status": "proposed",
        "approval": "not_approved",
        "mapping_status": "evaluated",
        "plan_status": "bound",
        "attempt": attempts,
        "artifact_sha256": current_context["artifact_sha256"],
        "recipe_digest": current_context["recipe_digest"],
        "plan_sha256": current_context["plan_sha256"],
        "projection_sha256": current_context["projection_sha256"],
        "acceptance_check_ids": ["api-smoke", "ui-snapshot", "visual-check"],
        "requirements": [
            {"requirement_id": "REQ-007", "criterion_id": "AC-001", "check_ids": ["ui-snapshot"]},
            {"requirement_id": "REQ-008", "criterion_id": "AC-002", "check_ids": ["ui-snapshot"]},
            {"requirement_id": "REQ-009", "criterion_id": "AC-003", "check_ids": ["api-smoke", "visual-check"]},
        ],
        "unmapped_requirement_ids": [],
        "unmapped_criterion_ids": [],
    }
    return rebind_spec_repair_fixture(result)


def rebind_spec_repair_fixture(status):
    """Keep fixture digests coherent when a test changes the bounded mapping rows."""
    mapping = status["acceptance_mapping"]
    mapping["plan_sha256"] = state._spec_plan_digest(
        mapping["recipe_digest"],
        mapping["acceptance_check_ids"],
        mapping["requirements"],
    )
    projection = {
        "schema_version": 1,
        "approval": "not_approved",
        "attempt": mapping["attempt"],
        "artifact_sha256": mapping["artifact_sha256"],
        "mapping_status": mapping["mapping_status"],
        "plan_status": mapping["plan_status"],
        "recipe_digest": mapping["recipe_digest"],
        "plan_sha256": mapping["plan_sha256"],
        "acceptance_check_ids": mapping["acceptance_check_ids"],
        "requirements": mapping["requirements"],
        "unmapped_requirement_ids": mapping["unmapped_requirement_ids"],
        "unmapped_criterion_ids": mapping["unmapped_criterion_ids"],
    }
    mapping["projection_sha256"] = state._digest(projection)
    latest_context = status["stages"]["spec"]["history"][-1]["spec_repair"]
    latest_context["plan_sha256"] = mapping["plan_sha256"]
    latest_context["projection_sha256"] = mapping["projection_sha256"]
    return status


class ReviewAttemptHistoryTests(unittest.TestCase):
    def test_preview_block_reason_is_retained_in_attempt_and_public_status(self):
        temporary, factory, run_id = make_factory([("PASS", "none", [])])
        try:
            repo = factory.repo
            store = factory.store
            revision = repo.revision
            analysis = sources.analyze(repo, revision)
            graph = sources.build_graph(analysis)
            recipe_digest = workflow._canonical_digest(None)
            edits = [{"path": "README.md", "content": "synthetic candidate\n"}]
            graph_digest = workflow._canonical_digest(graph)
            edit_digest = workflow._canonical_digest(edits)
            change_risk = risk.assess_change_risk(
                graph,
                analysis,
                edits,
                repo=repo,
                base_revision=revision,
                graph_digest=graph_digest,
                edit_digest=edit_digest,
                recipe_digest=recipe_digest,
            )
            artifacts = {
                "analyze": analysis,
                "graph": graph,
                "requirements": {
                    "summary": "Synthetic preview-reason fixture.",
                    "requirements": [
                        {
                            "id": "REQ-001",
                            "text": "Retain the preview stop reason.",
                            "source": "issue",
                            "evidence_paths": ["README.md"],
                        }
                    ],
                },
                "spec": {
                    "recipe_digest": recipe_digest,
                    "acceptance_mapping_status": "unevaluated",
                },
                "implement": {
                    "base_revision": revision,
                    "graph_digest": graph_digest,
                    "edit_digest": edit_digest,
                    "recipe_digest": recipe_digest,
                    "change_risk": change_risk,
                    "edits": edits,
                },
                "preview": {"revision": revision, "commit": revision},
            }

            def pass_review(stage):
                return lambda _artifact, _state: {
                    "verdict": "PASS",
                    "session_id": f"fixture-review-{stage}",
                    "evidence": ["synthetic stage evidence"],
                    "checks": [],
                }

            for stage in ("analyze", "graph", "requirements", "spec", "implement"):
                store.run_stage(
                    run_id,
                    stage,
                    lambda _state, artifact=artifacts[stage]: artifact,
                    pass_review(stage),
                )

            blocked_review = {
                "verdict": "BLOCK",
                "reviewer_verdict": "BLOCK",
                "checks_verdict": "PASS",
                "stop_source": "reviewer_only",
                "session_id": "fixture-preview-review",
                "evidence": ["Synthetic preview condition was not accepted."],
                "checks": [],
                "reason_code": "other",
                "feedback_ids": [],
                "feedback_status": "unidentified",
                "feedback_registry": [],
                "reviewer_feedback_ids": [],
            }
            with self.assertRaisesRegex(StateError, "blocked by review"):
                store.run_stage(
                    run_id,
                    "preview",
                    lambda _state: artifacts["preview"],
                    lambda _artifact, _state: blocked_review,
                )
            status = factory.status(run_id)
            row = status["stages"]["preview"]["history"][0]
            self.assertEqual(
                (
                    row["status"],
                    row["reviewer_verdict"],
                    row["stop_source"],
                    row["reason_code"],
                    row["feedback_status"],
                ),
                ("blocked", "BLOCK", "reviewer_only", "other", "unidentified"),
            )
            self.assertEqual(cli._safe_status(status)["stages"]["preview"]["history"], [row])
        finally:
            temporary.cleanup()

    def test_resuming_a_passed_stage_does_not_repeat_production_or_review(self):
        temporary, factory, run_id = make_factory([("PASS", "none", [])])
        try:
            state_before = factory.store.load(run_id)
            artifact = factory._produce(run_id, "analyze", state_before)
            calls = {"produce": 0, "review": 0}

            def produce(_state):
                calls["produce"] += 1
                return artifact

            def review(value, saved):
                calls["review"] += 1
                return factory._review("analyze", value, saved, run_id)

            first = factory.store.run_stage(run_id, "analyze", produce, review)
            self.assertEqual(calls, {"produce": 1, "review": 1})
            second = factory.store.run_stage(run_id, "analyze", produce, review)
            self.assertEqual(second, first)
            self.assertEqual(calls, {"produce": 1, "review": 1})
            saved = factory.store.load(run_id)["stages"]["analyze"]
            self.assertEqual((saved["status"], saved["attempts"]), ("passed", 1))
        finally:
            temporary.cleanup()

    def test_operator_approval_records_time_and_issue_or_review_fields_do_not_approve(self):
        temporary, factory, run_id = make_factory([("PASS", "none", [])])
        try:
            factory.store.require_operator_approval(run_id, "analyze")
            state_before = factory.store.load(run_id)
            artifact = factory._produce(run_id, "analyze", state_before)
            factory.store.run_stage(
                run_id,
                "analyze",
                lambda _state: artifact,
                lambda value, saved: factory._review("analyze", value, saved, run_id),
            )
            approved = factory.store.approve_stage(run_id, "analyze")
            approval = approved["operator_approvals"]["analyze"]
            self.assertIs(type(approval["approved_at_ms"]), int)
            self.assertGreater(approval["approved_at_ms"], 0)
            self.assertEqual(state.Store.operator_approval_status(approved, "analyze"), "approved")

            synthetic_model_and_issue_claim = copy.deepcopy(approved)
            synthetic_model_and_issue_claim["operator_approvals"] = {}
            synthetic_model_and_issue_claim["issue"]["operator_approval"] = "approved"
            synthetic_model_and_issue_claim["reviews"]["analyze"]["operator_approval"] = "approved"
            self.assertEqual(
                state.Store.operator_approval_status(synthetic_model_and_issue_claim, "analyze"),
                "pending",
            )
        finally:
            temporary.cleanup()

    def test_unknown_feedback_stays_unidentified_blocking_and_out_of_retry_input(self):
        temporary, factory, run_id = make_factory([("BLOCK", "insufficient_context", ["unknown-fixture-id"])])
        try:
            status, persisted = review_analyze(factory, run_id)
            stage = status["stages"]["analyze"]
            row = stage["history"][0]
            self.assertEqual(stage["status"], "blocked")
            self.assertEqual(stage["review"]["feedback_status"], "unidentified")
            self.assertEqual(stage["review"]["feedback_ids"], [])
            self.assertEqual(row["feedback_status"], "unidentified")
            self.assertEqual(row["feedback_ids"], [])
            self.assertEqual(persisted["reviews"]["analyze"]["feedback_status"], "unidentified")
            retry_feedback = workflow.Factory._retry_feedback(persisted, "analyze", for_worker=True)
            self.assertEqual(retry_feedback["feedback_status"], "unidentified")
            self.assertEqual(retry_feedback["feedback_ids"], [])
            safe_status = cli._safe_status(status)
            self.assertEqual(
                safe_status["stages"]["analyze"]["review"]["feedback_status"],
                "unidentified",
            )
            self.assertEqual(
                safe_status["stages"]["analyze"]["history"][0]["feedback_status"],
                "unidentified",
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(exit_code, 0, stderr.getvalue())
            cli_status = json.loads(stdout.getvalue())["status"]
            self.assertEqual(
                cli_status["stages"]["analyze"]["review"]["feedback_status"],
                "unidentified",
            )
            self.assertEqual(
                cli_status["stages"]["analyze"]["history"][0]["feedback_status"],
                "unidentified",
            )
            self.assertNotIn("unknown-fixture-id", json.dumps([status, persisted, retry_feedback]))

            private_marker = "UNTRUSTED_FEEDBACK_STATUS_SENTINEL"
            malformed = copy.deepcopy(status)
            malformed["stages"]["analyze"]["review"]["feedback_status"] = private_marker
            malformed["stages"]["analyze"]["history"][0]["feedback_status"] = private_marker
            safe_malformed = cli._safe_status(malformed)
            self.assertNotIn(
                "feedback_status",
                safe_malformed["stages"]["analyze"]["review"],
            )
            self.assertNotIn(
                "feedback_status",
                safe_malformed["stages"]["analyze"]["history"][0],
            )
            self.assertNotIn(private_marker, json.dumps(safe_malformed))

            invalid_ids = ("free text with spaces", "src/other.py", "x" * 65, "")
            invalid_temporary, invalid_factory, invalid_run_id = make_factory(
                [("BLOCK", "other", ["windows_paths", *invalid_ids])]
                + [("BLOCK", "other", [value]) for value in invalid_ids]
                + [("PASS", "none", [value]) for value in invalid_ids]
            )
            try:
                invalid_state = invalid_factory.store.load(invalid_run_id)
                invalid_artifact = invalid_factory._produce(
                    invalid_run_id, "analyze", invalid_state
                )

                def invalid_review():
                    return invalid_factory._review(
                        "analyze", invalid_artifact, invalid_state, invalid_run_id
                    )

                # A BLOCK is recorded without its invalid IDs.
                review = invalid_review()
                self.assertEqual(review["verdict"], "BLOCK")
                self.assertEqual(review["feedback_ids"], ["windows_paths"])
                self.assertEqual(review["feedback_status"], "identified")
                for value in invalid_ids:
                    with self.subTest(blocked=value):
                        review = invalid_review()
                        self.assertEqual(review["verdict"], "BLOCK")
                        self.assertEqual(review["feedback_ids"], [])
                        self.assertEqual(review["feedback_status"], "unidentified")
                # A PASS with one is still refused.
                for value in invalid_ids:
                    with (
                        self.subTest(passed=value),
                        self.assertRaisesRegex(agents.AgentError, "bounded IDs"),
                    ):
                        invalid_review()
            finally:
                invalid_temporary.cleanup()
        finally:
            temporary.cleanup()

    def test_passing_attempt_records_both_passes_and_no_stop(self):
        temporary, factory, run_id = make_factory([("PASS", "none", [])])
        try:
            state_before = factory.store.load(run_id)
            artifact = factory._produce(run_id, "analyze", state_before)
            factory.store.run_stage(
                run_id,
                "analyze",
                lambda _state: artifact,
                lambda value, saved: factory._review("analyze", value, saved, run_id),
            )
            status = factory.status(run_id)
            row = status["stages"]["analyze"]["history"][0]
            self.assertEqual(
                (
                    row["status"],
                    row["reviewer_verdict"],
                    row["checks_verdict"],
                    row["stop_source"],
                    row["reason_code"],
                    row["feedback_ids"],
                    row["failed_check_ids"],
                ),
                ("passed", "PASS", "PASS", "none", "none", [], []),
            )
        finally:
            temporary.cleanup()

    def test_real_review_store_and_status_distinguish_each_stop_source(self):
        cases = (
            (
                ("BLOCK", "insufficient_context", ["windows_paths"]),
                False,
                "BLOCK",
                "PASS",
                "reviewer_only",
                "insufficient_context",
                ["windows_paths"],
                [],
            ),
            (
                ("PASS", "none", []),
                True,
                "PASS",
                "BLOCK",
                "deterministic_only",
                "other",
                [],
                ["windows_paths"],
            ),
            (
                ("BLOCK", "other", ["windows_paths"]),
                True,
                "BLOCK",
                "BLOCK",
                "both",
                "other",
                ["windows_paths"],
                ["windows_paths"],
            ),
        )
        for response, bad_paths, reviewer, checks, source, reason, feedback, failed in cases:
            with self.subTest(stop_source=source):
                temporary, factory, run_id = make_factory([response])
                try:
                    status, persisted = review_analyze(factory, run_id, fail_paths=bad_paths)
                    row = status["stages"]["analyze"]["history"][0]
                    expected = {
                        "attempt": 1,
                        "status": "blocked",
                        "reviewer_verdict": reviewer,
                        "checks_verdict": checks,
                        "stop_source": source,
                        "reason_code": reason,
                        "feedback_ids": feedback,
                        "failed_check_ids": failed,
                    }
                    self.assertTrue(all(row.get(key) == value for key, value in expected.items()))
                    self.assertEqual(row["emitted_check_ids"], ["pinned_revision", "windows_paths"])
                    stored = persisted["stages"]["analyze"]["history"][0]
                    self.assertTrue(all(stored.get(key) == value for key, value in expected.items()))
                    self.assertEqual(
                        persisted["reviews"]["analyze"]["stop_source"], source
                    )
                    latest = status["stages"]["analyze"]["review"]
                    self.assertEqual(latest["verdict"], "BLOCK")
                    self.assertEqual(latest["stop_source"], source)
                    safe = cli._safe_status(status)
                    self.assertEqual(safe["stages"]["analyze"]["history"], [row])
                    if source == "deterministic_only":
                        self.assertEqual(latest["feedback_ids"], ["windows_paths"])
                        self.assertEqual(row["feedback_ids"], [])
                    public = json.dumps([status, safe], sort_keys=True)
                    for secret in (ISSUE_BODY, REVIEW_TEXT):
                        self.assertNotIn(secret, public)
                finally:
                    temporary.cleanup()

    def test_two_blocks_keep_immutable_ordinal_rows_and_latest_review(self):
        temporary, factory, run_id = make_factory(
            [
                ("BLOCK", "insufficient_context", ["windows_paths"]),
                ("BLOCK", "other", ["windows_paths"]),
            ]
        )
        try:
            first_status, _ = review_analyze(factory, run_id)
            first_row = copy.deepcopy(first_status["stages"]["analyze"]["history"][0])
            first_persisted = copy.deepcopy(
                factory.store.load(run_id)["stages"]["analyze"]["history"][0]
            )
            second_status, state_after_second = review_analyze(
                factory,
                run_id,
                fail_paths=True,
                retry_reason="review_feedback_applied",
            )
            rows = second_status["stages"]["analyze"]["history"]
            self.assertEqual([row["attempt"] for row in rows], [1, 2])
            self.assertEqual([row["status"] for row in rows], ["blocked", "blocked"])
            self.assertEqual(rows[0], first_row)
            self.assertEqual(
                state_after_second["stages"]["analyze"]["history"][0], first_persisted
            )
            self.assertEqual(
                (rows[0]["reason_code"], rows[0]["feedback_ids"], rows[0]["failed_check_ids"]),
                ("insufficient_context", ["windows_paths"], []),
            )
            self.assertEqual(
                (
                    rows[1]["reviewer_verdict"],
                    rows[1]["checks_verdict"],
                    rows[1]["stop_source"],
                    rows[1]["reason_code"],
                    rows[1]["feedback_ids"],
                    rows[1]["failed_check_ids"],
                ),
                ("BLOCK", "BLOCK", "both", "other", ["windows_paths"], ["windows_paths"]),
            )
            latest = second_status["stages"]["analyze"]["review"]
            self.assertEqual(
                (latest["verdict"], latest["reason_code"], latest["feedback_ids"]),
                ("BLOCK", "other", ["windows_paths"]),
            )
            self.assertEqual(
                cli._safe_status(second_status)["stages"]["analyze"]["history"], rows
            )
            self.assertTrue(check_ids(rows[0]["emitted_check_ids"]))
            self.assertTrue(check_ids(rows[1]["emitted_check_ids"]))
        finally:
            temporary.cleanup()

    def test_unidentified_analyze_block_status_does_not_recommend_unchanged_retry(self):
        action = (
            "Independent analysis review blocked this run. The saved review does not identify a specific cause. "
            "Keep this run stopped and have an operator inspect the pinned analysis or obtain independent evidence. "
            "Do not retry the unchanged artifact."
        )
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            status, _persisted = review_analyze(factory, run_id)
            stage = status["stages"]["analyze"]
            self.assertEqual(
                (
                    stage["status"],
                    stage["review"]["verdict"],
                    stage["review"]["reviewer_verdict"],
                    stage["review"]["checks_verdict"],
                    stage["review"]["stop_source"],
                    stage["review"]["reason_code"],
                    stage["review"]["feedback_status"],
                    stage["review"]["feedback_ids"],
                    stage["history"][-1]["failed_check_ids"],
                ),
                ("blocked", "BLOCK", "BLOCK", "PASS", "reviewer_only", "other", "unidentified", [], []),
            )
            self.assertTrue(status["checks"]["analyze"])
            self.assertTrue(all(item.get("passed") is True for item in status["checks"]["analyze"]))

            projected = cli._safe_status(status)
            self.assertEqual(projected["stop_gate"]["next_action"], action)

            fallback_status = copy.deepcopy(status)
            del fallback_status["stop_gate"]
            self.assertEqual(cli._safe_status(fallback_status)["stop_gate"]["next_action"], action)

            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(exit_code, 0, stderr.getvalue())
            cli_status = json.loads(stdout.getvalue())["status"]
            self.assertEqual(cli_status["stop_gate"]["next_action"], action)

            def assert_generic(candidate):
                safe = cli._safe_status(candidate)
                self.assertNotEqual(safe["stop_gate"]["next_action"], action)

            controls = []
            missing_feedback = copy.deepcopy(status)
            del missing_feedback["stages"]["analyze"]["review"]["feedback_ids"]
            controls.append(("missing feedback IDs", missing_feedback))
            malformed_feedback = copy.deepcopy(status)
            malformed_feedback["stages"]["analyze"]["review"]["feedback_ids"] = "unrecorded"
            controls.append(("malformed feedback IDs", malformed_feedback))
            identified_feedback = copy.deepcopy(status)
            identified_feedback["stages"]["analyze"]["review"]["feedback_ids"] = ["windows_paths"]
            controls.append(("identified feedback ID", identified_feedback))
            missing_failed_ids = copy.deepcopy(status)
            del missing_failed_ids["stages"]["analyze"]["history"][-1]["failed_check_ids"]
            controls.append(("missing failed check IDs", missing_failed_ids))
            failed_check_id = copy.deepcopy(status)
            failed_check_id["stages"]["analyze"]["history"][-1]["failed_check_ids"] = ["windows_paths"]
            controls.append(("failed check ID", failed_check_id))
            failed_check = copy.deepcopy(status)
            failed_check["checks"]["analyze"][0]["passed"] = False
            controls.append(("actual failed check", failed_check))
            deterministic_block = copy.deepcopy(status)
            deterministic_block["stages"]["analyze"]["review"]["checks_verdict"] = "BLOCK"
            controls.append(("deterministic rejection", deterministic_block))
            other_stage = copy.deepcopy(status)
            other_stage["stop_gate"]["stage"] = "graph"
            controls.append(("other stage", other_stage))
            malformed_gate = copy.deepcopy(status)
            malformed_gate["stop_gate"]["reason"] = ["malformed"]
            controls.append(("malformed explicit gate", malformed_gate))
            inconsistent_review = copy.deepcopy(status)
            inconsistent_review["stages"]["analyze"]["review"]["reviewer_verdict"] = "PASS"
            controls.append(("inconsistent review", inconsistent_review))
            for name, candidate in controls:
                with self.subTest(control=name):
                    assert_generic(candidate)

            retry_temporary, retry_factory, retry_run_id = make_factory([("BLOCK", "other", [])])
            try:
                retry_status, _ = review_analyze(retry_factory, retry_run_id, fail_paths=True)
                self.assertNotEqual(
                    cli._safe_status(retry_status)["stop_gate"]["next_action"], action
                )
            finally:
                retry_temporary.cleanup()
        finally:
            temporary.cleanup()

    def test_analysis_evidence_mismatch_and_unresolved_context_give_safe_next_steps(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            status, _persisted = review_analyze(factory, run_id)
            mismatch = copy.deepcopy(status)
            mismatch["stages"]["analyze"]["review"]["reason_code"] = "analysis_evidence_mismatch"
            mismatch["stages"]["analyze"]["history"][-1]["reason_code"] = "analysis_evidence_mismatch"
            feedback_id = "ev-" + "a" * 56
            mismatch["stages"]["analyze"]["review"]["feedback_ids"] = [feedback_id]
            mismatch["stages"]["analyze"]["review"]["feedback_status"] = "identified"
            mismatch["stages"]["analyze"]["history"][-1]["feedback_ids"] = [feedback_id]
            mismatch["stages"]["analyze"]["history"][-1]["feedback_status"] = "identified"
            mismatch_action = cli._safe_status(mismatch)["stop_gate"]["next_action"]
            self.assertIn("pinned revision", mismatch_action)
            self.assertIn("visible source files", mismatch_action)
            self.assertIn("saved inventory", mismatch_action)
            self.assertIn("bounded feedback IDs", mismatch_action)
            self.assertIn("Do not resend the unchanged analysis", mismatch_action)
            self.assertNotIn("analysis_evidence_mismatch", mismatch_action)
            self.assertNotIn("ev-", mismatch_action)

            inconsistent = copy.deepcopy(mismatch)
            inconsistent["stages"]["analyze"]["history"][-1]["feedback_ids"] = []
            generic_action = cli._safe_status(inconsistent)["stop_gate"]["next_action"]
            self.assertNotEqual(generic_action, mismatch_action)
            self.assertNotIn("pinned revision", generic_action)

            insufficient_temporary, insufficient_factory, insufficient_run = make_factory(
                [("BLOCK", "insufficient_context", ["unknown-fixture-id"])]
            )
            try:
                insufficient_status, _ = review_analyze(insufficient_factory, insufficient_run)
                action = cli._safe_status(insufficient_status)["stop_gate"]["next_action"]
                self.assertIn("visible source inventory", action)
                self.assertIn("evidence additions", action)
                self.assertIn("Do not resend the unchanged analysis", action)
                self.assertNotIn("retry this stage", action.lower())
            finally:
                insufficient_temporary.cleanup()
        finally:
            temporary.cleanup()

    def test_spec_diagnostics_are_whitelisted_and_drive_specific_status_guidance(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            status, _persisted = review_analyze(factory, run_id)
            raw_status = spec_diagnostic_status(status)
            projected = cli._safe_status(raw_status)
            self.assertEqual(
                projected["spec_diagnostics"],
                {
                    "missing_requirement_ids": ["REQ-008", "REQ-009"],
                    "acceptance_test_mapping": "passed",
                },
            )
            action = projected["stop_gate"]["next_action"]
            self.assertIn("REQ-008, REQ-009", action)
            self.assertIn("substantive, observable acceptance criteria", action)
            self.assertEqual(
                projected["spec_diagnostics"]["acceptance_test_mapping"], "passed"
            )
            self.assertNotIn("recipe", action.lower())
            self.assertIn("unapproved", action.lower())

            factory.status = lambda _run_id: raw_status
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(exit_code, 0, stderr.getvalue())
            cli_status = json.loads(stdout.getvalue())["status"]
            self.assertEqual(cli_status["spec_diagnostics"], projected["spec_diagnostics"])
            self.assertEqual(cli_status["stop_gate"]["next_action"], action)

            mapped_failure = spec_diagnostic_status(status, mapping="failed")
            mapped_action = cli._safe_status(mapped_failure)["stop_gate"]["next_action"]
            self.assertIn("REQ-008, REQ-009", mapped_action)
            self.assertIn("acceptance_test_mapping check failed", mapped_action)
            self.assertIn("operator-authored recipe", mapped_action)

            reviewer_only = spec_diagnostic_status(
                status, missing_ids=(), mapping="passed", reviewer_only=True
            )
            reviewer_safe = cli._safe_status(reviewer_only)
            self.assertEqual(reviewer_safe["spec_diagnostics"]["missing_requirement_ids"], [])
            self.assertEqual(reviewer_safe["spec_diagnostics"]["acceptance_test_mapping"], "passed")
            self.assertNotIn("acceptance_test_mapping check passed", reviewer_safe["stop_gate"]["next_action"])

            controls = []
            reversed_ids = spec_diagnostic_status(
                status, missing_ids=("REQ-009", "REQ-008")
            )
            controls.append(("coverage order differs", reversed_ids))
            stale_mapping = copy.deepcopy(raw_status)
            stale_mapping["spec_diagnostics"]["acceptance_test_mapping"] = []
            controls.append(("mapping has wrong type", stale_mapping))
            stale_check = copy.deepcopy(raw_status)
            stale_check["checks"]["spec"][1]["passed"] = False
            controls.append(("mapping result differs from check", stale_check))
            stale_history = copy.deepcopy(raw_status)
            stale_history["stages"]["spec"]["history"][-1]["emitted_check_ids"].pop()
            controls.append(("history emitted IDs differ", stale_history))
            stale_reason = copy.deepcopy(raw_status)
            stale_reason["stages"]["spec"]["history"][-1]["reason_code"] = "other"
            controls.append(("history reason differs", stale_reason))
            malformed_verdict = copy.deepcopy(raw_status)
            malformed_verdict["stages"]["spec"]["review"]["reviewer_verdict"] = []
            controls.append(("review verdict has wrong type", malformed_verdict))
            malformed_history_status = copy.deepcopy(raw_status)
            malformed_history_status["stages"]["spec"]["history"][-1]["status"] = {}
            controls.append(("history status has wrong type", malformed_history_status))
            wrong_stage = copy.deepcopy(raw_status)
            wrong_stage["stop_gate"]["stage"] = "requirements"
            controls.append(("diagnostic belongs to another gate", wrong_stage))
            for name, candidate in controls:
                with self.subTest(control=name):
                    safe = cli._safe_status(candidate)
                    self.assertNotIn("spec_diagnostics", safe)

            old_status = copy.deepcopy(raw_status)
            del old_status["spec_diagnostics"]
            old_safe = cli._safe_status(old_status)
            self.assertNotIn("spec_diagnostics", old_safe)
            self.assertNotIn("REQ-008", old_safe["stop_gate"]["next_action"])
            self.assertNotIn("ensure the recipe", old_safe["stop_gate"]["next_action"].lower())

            limited = copy.deepcopy(raw_status)
            latest = limited["stages"]["spec"]["history"][-1]
            limited["stages"]["spec"]["attempts"] = state.MAX_STAGE_ATTEMPTS
            limited["stages"]["spec"]["history"] = [
                {**copy.deepcopy(latest), "attempt": attempt}
                for attempt in range(1, state.MAX_STAGE_ATTEMPTS + 1)
            ]
            limited_action = cli._safe_status(limited)["stop_gate"]["next_action"]
            self.assertIn("attempt limit", limited_action.lower())
            self.assertIn("start a fresh run", limited_action.lower())
            self.assertIn("saved spec mapping", limited_action.lower())

            unknown_history = copy.deepcopy(raw_status)
            unknown_history["stages"]["spec"]["history"] = []
            unknown_action = cli._safe_status(unknown_history)["stop_gate"]["next_action"]
            self.assertNotIn("spec_diagnostics", cli._safe_status(unknown_history))
            self.assertIn("attempt count and history are incomplete", unknown_action.lower())
            self.assertNotIn("reached its 3-attempt limit", unknown_action.lower())
            self.assertNotIn("start a fresh run", unknown_action.lower())
            self.assertIn("do not retry this run", unknown_action.lower())
        finally:
            temporary.cleanup()

    def test_spec_repair_guidance_is_attempt_bound_and_preserves_review_gate(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            raw_status = spec_repair_status(factory.status(run_id))
            safe = cli._safe_status(raw_status)
            history = safe["stages"]["spec"]["history"]
            repair = history[-1]["spec_repair"]
            self.assertEqual(repair["attempt"], 1)
            self.assertEqual(len(repair["findings"]), 3)
            self.assertEqual(
                repair["findings"][2]["mapped_check_ids"],
                ["api-smoke", "visual-check"],
            )
            action = safe["stop_gate"]["next_action"]
            self.assertIn("Review the following findings from spec attempt 1", action)
            self.assertIn("REQ-007 (missing_scenario)", action)
            self.assertIn("REQ-008/AC-002 (precondition_mismatch)", action)
            self.assertIn("REQ-009/AC-003/api-smoke (check_observation_mismatch)", action)
            self.assertIn("only when a mismatch is confirmed", action)
            self.assertIn("Keep the specification unapproved", action)
            self.assertIn("fresh independent review", action)
            self.assertNotIn(ISSUE_BODY, json.dumps(safe))
            self.assertNotIn(REVIEW_TEXT, json.dumps(safe))

            factory.status = lambda _run: raw_status
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(exit_code, 0, stderr.getvalue())
            cli_status = json.loads(stdout.getvalue())["status"]
            self.assertEqual(
                cli_status["stages"]["spec"]["history"][-1]["spec_repair"],
                repair,
            )
            self.assertEqual(cli_status["stop_gate"]["next_action"], action)

            historical = spec_repair_status(factory.status(run_id), attempts=2)
            historical_safe = cli._safe_status(historical)
            historical_rows = historical_safe["stages"]["spec"]["history"]
            self.assertEqual(historical_rows[0]["spec_repair"]["attempt"], 1)
            self.assertEqual(historical_rows[0]["spec_repair"]["artifact_sha256"], "1" * 64)
            self.assertEqual(historical_rows[1]["spec_repair"]["attempt"], 2)
            self.assertEqual(historical_rows[1]["spec_repair"]["artifact_sha256"], "a" * 64)
            self.assertIn("spec attempt 2", historical_safe["stop_gate"]["next_action"])
            self.assertNotIn("spec attempt 1", historical_safe["stop_gate"]["next_action"])

            limited = spec_repair_status(factory.status(run_id), attempts=3)
            limit_safe = cli._safe_status(limited)
            limit_action = limit_safe["stop_gate"]["next_action"]
            self.assertIn("3-attempt spec limit is exhausted", limit_action)
            self.assertIn("Do not retry this run", limit_action)
            self.assertIn("Start a fresh run", limit_action)
            self.assertIn("REQ-009/AC-003/api-smoke", limit_action)

            checks: list[tuple[str, dict[str, Any], bool]] = []
            wrong_attempt = copy.deepcopy(raw_status)
            wrong_attempt["stages"]["spec"]["history"][-1]["spec_repair"]["attempt"] = 2
            checks.append(("wrong attempt", wrong_attempt, False))
            wrong_reason = copy.deepcopy(raw_status)
            wrong_reason["stages"]["spec"]["review"]["reason_code"] = "other"
            wrong_reason["stages"]["spec"]["history"][-1]["reason_code"] = "other"
            checks.append(("wrong review reason", wrong_reason, False))
            failed_checks = copy.deepcopy(raw_status)
            failed_checks["stages"]["spec"]["history"][-1]["failed_check_ids"] = ["coverage:REQ-008"]
            checks.append(("deterministic failure", failed_checks, False))
            wrong_artifact = copy.deepcopy(raw_status)
            wrong_artifact["acceptance_mapping"]["artifact_sha256"] = "f" * 64
            checks.append(("mapping artifact differs", wrong_artifact, True))
            wrong_recipe = copy.deepcopy(raw_status)
            wrong_recipe["acceptance_mapping"]["recipe_digest"] = "f" * 64
            checks.append(("mapping recipe differs", wrong_recipe, True))
            wrong_plan = copy.deepcopy(raw_status)
            wrong_plan["acceptance_mapping"]["plan_sha256"] = "f" * 64
            checks.append(("mapping plan differs", wrong_plan, True))
            wrong_projection = copy.deepcopy(raw_status)
            wrong_projection["acceptance_mapping"]["requirements"][1]["criterion_id"] = "AC-004"
            checks.append(("mapping row differs", wrong_projection, True))
            untrusted = copy.deepcopy(raw_status)
            untrusted["stages"]["spec"]["history"][-1]["spec_repair"]["untrusted_note"] = RAW_CAUSE
            checks.append(("unexpected repair text", untrusted, False))
            for name, candidate, retain_attempt_context in checks:
                with self.subTest(control=name):
                    projected = cli._safe_status(candidate)
                    projected_history = projected["stages"]["spec"]["history"]
                    projected_latest = projected_history[-1]
                    self.assertEqual("spec_repair" in projected_latest, retain_attempt_context)
                    self.assertNotIn("Review the following findings", projected["stop_gate"]["next_action"])
                    self.assertNotIn(RAW_CAUSE, json.dumps(projected))

            many = spec_repair_status(factory.status(run_id))
            rows: list[dict[str, Any]] = []
            findings: list[dict[str, Any]] = []
            configured_checks: list[str] = []
            gap_kinds = (
                "precondition_mismatch",
                "trigger_mismatch",
                "outcome_mismatch",
                "check_observation_mismatch",
            )
            for index in range(1, 9):
                requirement_id = f"REQ-{index:03d}"
                criterion_id = f"AC-{index:03d}"
                check_id = f"check-{index:02d}"
                configured_checks.append(check_id)
                rows.append(
                    {
                        "requirement_id": requirement_id,
                        "criterion_id": criterion_id,
                        "check_ids": [check_id],
                    }
                )
                for gap_kind in gap_kinds:
                    findings.append(
                        {
                            "requirement_id": requirement_id,
                            "criterion_id": criterion_id,
                            "check_id": check_id if gap_kind == "check_observation_mismatch" else None,
                            "gap_kind": gap_kind,
                            "mapped_check_ids": [check_id],
                        }
                    )
            many["stages"]["spec"]["history"][-1]["spec_repair"]["findings"] = findings
            many["acceptance_mapping"]["requirements"] = rows
            many["acceptance_mapping"]["acceptance_check_ids"] = sorted(configured_checks)
            many = rebind_spec_repair_fixture(many)
            many_safe = cli._safe_status(many)
            self.assertEqual(
                len(many_safe["stages"]["spec"]["history"][-1]["spec_repair"]["findings"]),
                32,
            )
            self.assertIn("REQ-008/AC-008/check-08", many_safe["stop_gate"]["next_action"])
        finally:
            temporary.cleanup()

    def test_unidentified_requirements_block_points_to_human_issue_review(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            status, _persisted = review_analyze(factory, run_id)
            status = requirements_block_status(status)

            safe = cli._safe_status(status)
            action = safe["stop_gate"]["next_action"]
            self.assertIn("pinned issue", action)
            self.assertIn("saved review evidence", action)
            self.assertIn("Do not assume their text can be viewed", action)
            self.assertIn("obtain new verified evidence", action)
            self.assertNotIn("retry this stage", action.lower())
            self.assertEqual(safe["stop_gate"]["reason"], "review_blocked")
            self.assertEqual(safe["issue"]["number"], 58)
            self.assertNotIn(ISSUE_BODY, json.dumps(safe, sort_keys=True))

            stdout = io.StringIO()
            stderr = io.StringIO()
            factory.status = lambda _run: status
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(exit_code, 0, stderr.getvalue())
            cli_status = json.loads(stdout.getvalue())["status"]
            self.assertEqual(cli_status["stop_gate"]["next_action"], action)

            controls = []
            identified = copy.deepcopy(status)
            identified["stages"]["requirements"]["review"]["feedback_ids"] = ["REQ-001"]
            identified["stages"]["requirements"]["history"][-1]["feedback_ids"] = ["REQ-001"]
            controls.append(("identified feedback", identified))
            failed_check = copy.deepcopy(status)
            failed_check["checks"]["requirements"][0]["passed"] = False
            controls.append(("failed requirement check", failed_check))
            wrong_reason = copy.deepcopy(status)
            wrong_reason["stages"]["requirements"]["review"]["reason_code"] = "other"
            controls.append(("different review reason", wrong_reason))
            wrong_checks = copy.deepcopy(status)
            wrong_checks["stages"]["requirements"]["review"]["failed_check_ids"] = ["other_check"]
            controls.append(("different failed checks", wrong_checks))
            missing_history_id = copy.deepcopy(status)
            del missing_history_id["stages"]["requirements"]["history"][-1]["emitted_check_ids"]
            controls.append(("missing emitted check IDs", missing_history_id))
            for name, candidate in controls:
                with self.subTest(control=name):
                    projected = cli._safe_status(candidate)
                    self.assertIn(
                        "not verified as available in private local storage",
                        projected["stop_gate"]["next_action"],
                    )
        finally:
            temporary.cleanup()

    def test_attempt_limit_and_unidentified_block_are_both_shown(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            status, _persisted = review_analyze(factory, run_id)
            status = requirements_block_status(status)
            requirements = status["stages"]["requirements"]
            requirements["attempts"] = state.MAX_STAGE_ATTEMPTS
            last = requirements["history"][-1]
            requirements["history"] = [
                {**copy.deepcopy(last), "attempt": attempt}
                for attempt in range(1, state.MAX_STAGE_ATTEMPTS + 1)
            ]
            safe = cli._safe_status(status)
            action = safe["stop_gate"]["next_action"]
            self.assertIn("pinned issue", action)
            self.assertIn("saved review evidence", action)
            self.assertIn("requirements limit", action.lower())
            self.assertIn("start a new run", action.lower())
            self.assertIn("do not retry", action.lower())
            self.assertEqual(safe["stop_gate"]["reason"], "review_blocked")

            invalid_attempts = (None, True, 3.0, state.MAX_STAGE_ATTEMPTS + 1, state.MAX_STAGE_ATTEMPTS - 1)
            for attempts in invalid_attempts:
                with self.subTest(attempts=attempts):
                    candidate = copy.deepcopy(status)
                    if attempts is None:
                        del candidate["stages"]["requirements"]["attempts"]
                    else:
                        candidate["stages"]["requirements"]["attempts"] = attempts
                    projected = cli._safe_status(candidate)
                    self.assertIn("do not retry", projected["stop_gate"]["next_action"].lower())
                    self.assertNotIn("reached its 3-attempt limit", projected["stop_gate"]["next_action"].lower())
        finally:
            temporary.cleanup()

    def test_failed_classification_stays_on_its_history_row_after_retry(self):
        temporary, factory, run_id = make_factory([("PASS", "none", [])])
        raw_error = "RAW_TIMEOUT_HISTORY_SENTINEL"
        try:
            def fail(_state):
                raise agents.AgentTimeoutError(raw_error)

            with self.assertRaises(StateError):
                factory.store.run_stage(
                    run_id,
                    "analyze",
                    fail,
                    lambda _artifact, _state: self.fail("review should not run"),
                )

            first_status = factory.status(run_id)
            first_row = first_status["stages"]["analyze"]["history"][0]
            self.assertEqual(first_row["failure_class"], "model_timeout")
            self.assertNotIn(raw_error, json.dumps(first_status))
            first_safe = cli._safe_status(first_status)
            self.assertEqual(
                first_safe["stages"]["analyze"]["history"][0]["failure_class"],
                "model_timeout",
            )
            self.assertNotIn(raw_error, json.dumps(first_safe))

            state_before = factory.store.load(run_id)
            artifact = factory._produce(run_id, "analyze", state_before)
            factory.store.run_stage(
                run_id,
                "analyze",
                lambda _state: artifact,
                lambda value, saved: factory._review("analyze", value, saved, run_id),
            )
            status = factory.status(run_id)
            history = status["stages"]["analyze"]["history"]
            self.assertEqual(history[0]["failure_class"], "model_timeout")
            self.assertEqual(history[1]["status"], "passed")
            self.assertNotIn("failure_class", history[1])
            safe_history = cli._safe_status(status)["stages"]["analyze"]["history"]
            self.assertEqual(safe_history[0]["failure_class"], "model_timeout")
            self.assertNotIn("failure_class", safe_history[1])
        finally:
            temporary.cleanup()

    def test_legacy_rows_are_readable_as_unrecorded_without_private_text(self):
        temporary, factory, run_id = make_factory([])
        try:
            saved = factory.store.load(run_id)
            latest_review = {
                "verdict": "BLOCK",
                "session_id": "old-review-2",
                "evidence": ["RAW_REVIEW_SENTINEL_2"],
                "checks": [],
                "reason_code": "other",
                "feedback_ids": ["OLD-2"],
            }
            history = []
            for attempt in (1, 2):
                cause = {"type": "StateError", "message": f"{RAW_CAUSE}_{attempt}"}
                old_review = dict(
                    latest_review,
                    session_id=f"old-review-{attempt}",
                    evidence=[f"RAW_REVIEW_SENTINEL_{attempt}"],
                    feedback_ids=[f"OLD-{attempt}"],
                )
                history.append(
                    {
                        "attempt": attempt,
                        "status": "blocked",
                        "cause": cause,
                        "artifact_sha256": state._digest({"artifact": attempt}),
                        "review_sha256": state._digest(old_review),
                        "prerequisites": {},
                    }
                )
            saved["stages"]["analyze"] = {
                "status": "blocked",
                "attempts": 2,
                "history": history,
                "cause": history[-1]["cause"],
            }
            saved["reviews"] = {"analyze": latest_review}
            saved["checks"] = {"analyze": []}
            saved["evidence"] = [
                {
                    "stage": "analyze",
                    "attempt": attempt,
                    "session_id": f"old-review-{attempt}",
                    "items": [f"RAW_EVIDENCE_SENTINEL_{attempt}"],
                }
                for attempt in (1, 2)
            ]
            database = factory.store.run_dir(run_id) / "state.sqlite3"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                state.Store._write_state(connection, saved)
                connection.commit()

            loaded = factory.store.load(run_id)
            self.assertEqual(loaded["stages"]["analyze"]["attempts"], 2)
            status = factory.status(run_id)
            rows = status["stages"]["analyze"]["history"]
            self.assertEqual([row["attempt"] for row in rows], [1, 2])
            for row in rows:
                for key in STATUS_FIELDS:
                    self.assertEqual(row.get(key), "unrecorded")
                self.assertEqual(row["emitted_check_ids"], "unrecorded")
            self.assertEqual(
                status["stages"]["analyze"]["review"]["feedback_ids"], ["OLD-2"]
            )
            safe = cli._safe_status(status)
            safe_rows = safe["stages"]["analyze"]["history"]
            for row in safe_rows:
                for key in STATUS_FIELDS:
                    self.assertEqual(row[key], "unrecorded")
            text = json.dumps([status, safe], sort_keys=True)
            for secret in (
                ISSUE_BODY,
                REVIEW_TEXT,
                RAW_CAUSE,
                "RAW_REVIEW_SENTINEL",
                "RAW_EVIDENCE_SENTINEL",
            ):
                self.assertNotIn(secret, text)
        finally:
            temporary.cleanup()

    def test_optional_failed_class_extension_remains_readable(self):
        temporary, factory, run_id = make_factory([])
        try:
            saved = factory.store.load(run_id)
            cause = {"type": "AgentTimeoutError", "message": "bounded failure detail"}
            saved["stages"]["analyze"] = {
                "status": "failed",
                "attempts": 1,
                "history": [
                    {
                        "attempt": 1,
                        "status": "failed",
                        "cause": cause,
                        "failure_class": "model_timeout",
                    }
                ],
                "cause": cause,
            }
            database = factory.store.run_dir(run_id) / "state.sqlite3"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                state.Store._write_state(connection, saved)
                connection.commit()
            loaded = factory.store.load(run_id)
            self.assertEqual(
                loaded["stages"]["analyze"]["history"][0]["failure_class"],
                "model_timeout",
            )
            history = factory.status(run_id)["stages"]["analyze"]["history"]
            self.assertEqual(history[0]["status"], "failed")
            for key in STATUS_FIELDS:
                self.assertEqual(history[0][key], "unrecorded")
            malformed = copy.deepcopy(loaded)
            malformed["stages"]["analyze"]["history"][0]["failure_class"] = "unbounded_custom_class"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                state.Store._write_state(connection, malformed)
                connection.commit()
            with self.assertRaises(StateError):
                factory.store.load(run_id)
        finally:
            temporary.cleanup()

    def test_status_filters_malformed_and_unemitted_ids_and_caps_each_list(self):
        emitted = [f"check-{index:02d}" for index in range(12)]
        marker = "NESTED_PRIVATE_SENTINEL_58"
        raw = {
            "run_id": "a" * 32,
            "revision": "b" * 40,
            "stages": {
                "analyze": {
                    "status": "blocked",
                    "attempts": 1,
                    "review": {
                        "verdict": {"private": marker},
                        "session_id": "review-malformed",
                        "reviewer_verdict": {"private": marker},
                        "checks_verdict": [],
                        "stop_source": {"private": marker},
                        "reason_code": {"private": marker},
                        "feedback_ids": [{"private": marker}],
                    },
                    "history": [
                        {
                            "attempt": 1,
                            "status": "blocked",
                            "reviewer_verdict": "BLOCK",
                            "checks_verdict": "BLOCK",
                            "stop_source": "both",
                            "reason_code": {"private": marker},
                            "feedback_ids": [f"REV-{index}" for index in range(11)]
                            + [{"private": marker}],
                            "failed_check_ids": ["invented-check", {"private": marker}, "bad id"]
                            + emitted
                            + [{"private": marker}],
                        }
                    ],
                }
            },
            "checks": {
                "analyze": [{"id": identifier, "passed": False} for identifier in emitted]
            },
        }
        safe = cli._safe_status(raw)
        row = safe["stages"]["analyze"]["history"][0]
        self.assertEqual(row["reason_code"], "unrecorded")
        self.assertEqual(row["feedback_ids"], [f"REV-{index}" for index in range(10)])
        self.assertEqual(row["emitted_check_ids"], emitted)
        self.assertEqual(row["failed_check_ids"], emitted[:10])
        self.assertNotIn(marker, json.dumps(safe))
        malformed_review = workflow._status_review(
            "analyze",
            {
                "verdict": "BLOCK",
                "session_id": "review-malformed",
                "reviewer_verdict": {"private": marker},
                "checks_verdict": [],
                "stop_source": {"private": marker},
                "reason_code": {"private": marker},
                "feedback_ids": [],
            },
        )
        self.assertNotIn("reviewer_verdict", malformed_review)

        older = {
            "run_id": "c" * 32,
            "revision": "d" * 40,
            "stages": {
                "analyze": {
                    "status": "blocked",
                    "attempts": 1,
                    "history": [
                        {
                            "attempt": 1,
                            "status": "blocked",
                            "reviewer_verdict": "BLOCK",
                            "checks_verdict": "PASS",
                            "stop_source": "reviewer_only",
                            "reason_code": "other",
                            "feedback_ids": ["REV-OLD"],
                            "emitted_check_ids": ["old-check"],
                            "failed_check_ids": ["old-check"],
                        }
                    ],
                }
            },
            "checks": {"analyze": [{"id": "new-check", "passed": True}]},
        }
        old_safe = cli._safe_status(older)
        self.assertEqual(
            old_safe["stages"]["analyze"]["history"][0]["failed_check_ids"],
            ["old-check"],
        )

    def test_prefixed_check_id_may_use_the_full_recipe_identifier_bound(self):
        check_id = "test:" + "x" * 64
        self.assertEqual(len(check_id), 69)
        with tempfile.TemporaryDirectory(prefix="factory-long-check-id-") as temporary:
            store = state.Store(Path(temporary).resolve())
            run_id = store.create(REVISION)
            review = {
                "verdict": "BLOCK",
                "reviewer_verdict": "PASS",
                "checks_verdict": "BLOCK",
                "stop_source": "deterministic_only",
                "session_id": "review-long-id",
                "evidence": ["bounded review evidence"],
                "checks": [{"id": check_id, "passed": False}],
                "reason_code": "other",
                "feedback_ids": [check_id],
                "reviewer_feedback_ids": [],
            }
            with self.assertRaisesRegex(StateError, "blocked by review"):
                store.run_stage(
                    run_id,
                    "analyze",
                    lambda _state: {"fixture": "artifact"},
                    lambda _artifact, _state: review,
                )
            persisted = store.load(run_id)["stages"]["analyze"]["history"][0]
            self.assertEqual(persisted["failed_check_ids"], [check_id])
            self.assertEqual(persisted["emitted_check_ids"], [check_id])

            raw_status = {
                "run_id": run_id,
                "revision": REVISION,
                "stages": {
                    "analyze": {
                        "status": "blocked",
                        "attempts": 1,
                        "history": [persisted],
                        "review": {
                            "verdict": "BLOCK",
                            "session_id": "review-long-id",
                            "reviewer_verdict": "PASS",
                            "checks_verdict": "BLOCK",
                            "stop_source": "deterministic_only",
                            "reason_code": "other",
                            "feedback_ids": [check_id],
                        },
                    }
                },
                "checks": {"analyze": [{"id": check_id, "passed": False}]},
            }
            safe_status = cli._safe_status(raw_status)
            safe_stage = safe_status["stages"]["analyze"]
            safe_row = safe_stage["history"][0]
            self.assertEqual(safe_row["failed_check_ids"], [check_id])
            self.assertEqual(safe_row["emitted_check_ids"], [check_id])
            self.assertEqual(safe_stage["review"]["feedback_ids"], [check_id])

    def test_current_maximum_emitted_checks_survives_store_status_and_cli(self):
        check_ids = [f"test:{index:064x}" for index in range(133)]
        self.assertEqual(len(check_ids[-1]), 69)
        with tempfile.TemporaryDirectory(prefix="factory-review-check-limit-") as temporary:
            store = state.Store(Path(temporary).resolve())
            run_id = store.create(REVISION)
            checks = [
                {"id": identifier, "passed": index != 0}
                for index, identifier in enumerate(check_ids)
            ]
            review = {
                "verdict": "BLOCK",
                "reviewer_verdict": "PASS",
                "checks_verdict": "BLOCK",
                "stop_source": "deterministic_only",
                "session_id": "review-133-checks",
                "evidence": ["bounded review evidence"],
                "checks": checks,
                "reason_code": "other",
                "feedback_ids": [check_ids[0]],
                "reviewer_feedback_ids": [],
            }
            with self.assertRaisesRegex(StateError, "blocked by review"):
                store.run_stage(
                    run_id,
                    "analyze",
                    lambda _state: {"fixture": "artifact"},
                    lambda _artifact, _state: review,
                )

            persisted = store.load(run_id)
            history_entry = persisted["stages"]["analyze"]["history"][0]
            self.assertEqual(history_entry["emitted_check_ids"], check_ids)
            self.assertEqual(history_entry["failed_check_ids"], [check_ids[0]])

            factory = object.__new__(workflow.Factory)
            factory.store = store
            factory.recipe = None
            public = factory.status(run_id)
            public_history = public["stages"]["analyze"]["history"][0]
            self.assertEqual(public_history["emitted_check_ids"], check_ids)
            self.assertEqual(len(public["checks"]["analyze"]), 133)

            safe = cli._safe_status(public)
            safe_history = safe["stages"]["analyze"]["history"][0]
            self.assertEqual(safe_history["emitted_check_ids"], check_ids)
            self.assertEqual(safe_history["failed_check_ids"], [check_ids[0]])
            self.assertEqual(len(safe["checks"]["analyze"]), 133)


class RequirementRepairEvidenceTests(unittest.TestCase):
    candidate_texts = {
        1: "Synthetic checkout requirement wording, attempt one.",
        2: "Reworded synthetic checkout requirement, attempt two.",
        3: "Third synthetic checkout requirement wording.",
    }
    reviewer_texts = {
        attempt: f"RAW_REQUIREMENTS_REVIEW_NARRATIVE_ATTEMPT_{attempt}"
        for attempt in candidate_texts
    }

    @staticmethod
    def _make_scoped_factory(root: Path):
        repository = root / "repo"
        repository.mkdir()
        git(repository, "init", "-q")
        git(repository, "config", "user.email", "fixture@example.invalid")
        git(repository, "config", "user.name", "Review History Fixture")
        (repository / "README.md").write_text("fixture\n", encoding="utf-8")
        git(repository, "add", "README.md")
        git(repository, "commit", "-qm", "fixture")
        repo = workflow.Repository(repository)

        recipe_value = {
            "version": 1,
            "image": "sha256:" + "a" * 64,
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
            "health_path": "/",
            "checks": [
                {
                    "id": "synthetic-check",
                    "category": "static",
                    "description": "Check the synthetic fixture.",
                    "argv": ["python3", "-I", "-c", "pass"],
                }
            ],
        }
        recipe_path = root / "recipe.json"
        recipe_path.write_text(json.dumps(recipe_value), encoding="utf-8")
        normalized_recipe = workflow.preview.normalize_recipe(recipe_value)
        issue = {
            "number": 58,
            "title": "scoped synthetic issue",
            "body": ISSUE_BODY,
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/58",
            "repository": "example/repo",
        }
        grant_value = {
            "schema_version": 1,
            "repo_root": str(repo.root),
            "git_common_dir": str(repo.common_dir),
            "base_revision": repo.revision,
            "issue": "example/repo#58",
            "issue_sha256": self_host.issue_digest(issue, repo.revision),
            "paths": ["README.md"],
            "runner_sha256": self_host.runner_sha256(),
            "recipe_sha256": self_host.recipe_digest(normalized_recipe),
            "image_id": recipe_value["image"],
        }
        grant_path = root / "grant.json"
        grant_path.write_text(json.dumps(grant_value), encoding="utf-8")
        grant_path.chmod(0o600)
        grant = self_host.load_grant(grant_path, repo)
        factory = workflow.Factory(
            repo,
            ReviewAgents([]),
            normalized_recipe,
            self_host=grant,
        )
        run_id = factory.new_run()
        factory.store.bind_issue(run_id, issue, self_host=grant.record())
        return factory, run_id, recipe_path, grant_path, grant_value, recipe_value

    @staticmethod
    def _advance_prerequisites(factory, run_id):
        self_host_scope = (
            factory._scope_record()
            if getattr(factory, "_self_host_grant", None) is not None
            else None
        )
        for stage in ("analyze", "graph"):
            kwargs = {"self_host": self_host_scope} if self_host_scope is not None else {}
            factory.store.run_stage(
                run_id,
                stage,
                lambda _state, current=stage: {
                    "stage": current,
                    "summary": f"synthetic {current} artifact",
                },
                lambda _artifact, _state, current=stage: {
                    "verdict": "PASS",
                    "evidence": [f"independent synthetic {current} review"],
                    "session_id": f"review-{current}",
                },
                **kwargs,
            )

    @staticmethod
    def _repair_metadata(*, finding_requirement_id="REQ-001"):
        evidence_id = "evc-" + "1" * 32
        return {
            "input_sha256": "a" * 64,
            "evidence_catalog_sha256": state.requirement_evidence_catalog_digest(
                [evidence_id]
            ),
            "evidence_ids": [evidence_id],
            "findings": [
                {
                    "requirement_id": finding_requirement_id,
                    "evidence_id": evidence_id,
                    "gap_kind": "missing_behavior",
                }
            ],
        }

    def _blocked_attempt(
        self,
        factory,
        run_id,
        attempt,
        *,
        unidentified=False,
        include_repair=True,
        events=None,
    ):
        candidate_text = self.candidate_texts[attempt]
        metadata = self._repair_metadata(
            finding_requirement_id=None if unidentified else "REQ-001"
        )
        feedback_ids = [] if unidentified else ["REQ-001"]
        feedback_status = "unidentified" if unidentified else "identified"
        artifact = {
            "stage": "requirements",
            "summary": f"synthetic requirements attempt {attempt}",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": candidate_text,
                    "source": "issue",
                    "evidence_paths": ["README.md"],
                }
            ],
        }

        def observe_retry_state(value):
            if attempt > 1:
                history = value["stages"]["requirements"]["history"]
                self.assertEqual(history[-1]["status"], "blocked")
                self.assertNotIn(
                    self.candidate_texts[attempt - 1], json.dumps(history[-1])
                )
                self.assertNotIn(
                    self.reviewer_texts[attempt - 1], json.dumps(history[-1])
                )
            return copy.deepcopy(artifact)

        review = {
            "verdict": "BLOCK",
            "reviewer_verdict": "BLOCK",
            "checks_verdict": "PASS",
            "stop_source": "reviewer_only",
            "reason_code": "requirement_mismatch",
            "feedback_ids": feedback_ids,
            "reviewer_feedback_ids": feedback_ids,
            "feedback_status": feedback_status,
            "feedback_registry": (
                [{"id": "REQ-001", "provenance": "candidate_requirement"}]
                if feedback_ids
                else []
            ),
            "evidence": [self.reviewer_texts[attempt]],
            "session_id": f"review-requirements-{attempt}",
            "checks": [{"id": "stable_requirement_ids", "passed": True}],
            "request_settings": {"model": "fixture-model", "effort": "standard"},
        }
        if include_repair:
            review["requirement_repair"] = metadata
        try:
            self_host_scope = (
                factory._scope_record()
                if getattr(factory, "_self_host_grant", None) is not None
                else None
            )
            factory.store.run_stage(
                run_id,
                "requirements",
                observe_retry_state,
                lambda _artifact, _state: copy.deepcopy(review),
                retry_reason=("review_feedback_applied" if attempt > 1 and not unidentified else None),
                event_sink=events.append if events is not None else None,
                **({"self_host": self_host_scope} if self_host_scope is not None else {}),
            )
        except StateError as exc:
            if "blocked by review" not in str(exc):
                raise
        else:
            raise AssertionError("independent requirements BLOCK was expected")
        return artifact

    def test_attempt_bound_candidate_text_is_local_only_and_budget_stops_at_three(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            self._advance_prerequisites(factory, run_id)
            events = []
            saved_artifacts = {}
            for attempt in (1, 2, 3):
                saved_artifacts[attempt] = self._blocked_attempt(
                    factory, run_id, attempt, events=events
                )

                evidence = factory.store.requirement_evidence(run_id, attempt)
                self.assertEqual(
                    evidence,
                    [
                        {
                            "requirement_id": "REQ-001",
                            "text": self.candidate_texts[attempt],
                        }
                    ],
                )
                self.assertNotIn(self.reviewer_texts[attempt], json.dumps(evidence))

                cli_stdout = io.StringIO()
                cli_stderr = io.StringIO()
                with contextlib.redirect_stdout(cli_stdout), contextlib.redirect_stderr(cli_stderr):
                    exit_code = cli.main(
                        [
                            "requirement-evidence",
                            "--repo",
                            str(factory.repo.root),
                            "--run",
                            run_id,
                            "--attempt",
                            str(attempt),
                        ],
                        factory_factory=lambda *_args: factory,
                    )
                self.assertEqual(exit_code, 0, cli_stderr.getvalue())
                cli_evidence = json.loads(cli_stdout.getvalue())
                self.assertEqual(cli_evidence["attempt"], attempt)
                self.assertEqual(
                    cli_evidence["requirements"][0]["text"],
                    self.candidate_texts[attempt],
                )
                self.assertNotIn(self.reviewer_texts[attempt], cli_stdout.getvalue())
                for other_attempt, other_text in self.candidate_texts.items():
                    if other_attempt != attempt:
                        self.assertNotIn(other_text, cli_stdout.getvalue())

            self.assertEqual(
                [event["attempt"] for event in events if event["state"] == "blocked"],
                [1, 2, 3],
            )
            self.assertTrue(
                all(
                    set(event) == {"time", "run_id", "stage", "attempt", "state"}
                    for event in events
                )
            )
            self.assertNotIn(
                "RAW_REQUIREMENTS_REVIEW_NARRATIVE",
                json.dumps(events),
            )
            for raw_text in self.candidate_texts.values():
                self.assertNotIn(raw_text, json.dumps(events))

            status = factory.status(run_id)
            status_json = json.dumps(status)
            self.assertEqual(status["stages"]["requirements"]["status"], "blocked")
            self.assertEqual(status["stages"]["requirements"]["attempts"], 3)
            for raw_text in (*self.candidate_texts.values(), *self.reviewer_texts.values()):
                self.assertNotIn(raw_text, status_json)
            public = cli._safe_status(status)
            public_json = json.dumps(public)
            for raw_text in (*self.candidate_texts.values(), *self.reviewer_texts.values()):
                self.assertNotIn(raw_text, public_json)

            status_stdout = io.StringIO()
            status_stderr = io.StringIO()
            with contextlib.redirect_stdout(status_stdout), contextlib.redirect_stderr(status_stderr):
                status_exit = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(status_exit, 0, status_stderr.getvalue())
            status_cli_json = status_stdout.getvalue()
            for raw_text in (*self.candidate_texts.values(), *self.reviewer_texts.values()):
                self.assertNotIn(raw_text, status_cli_json)

            state_snapshot = factory.store.load(run_id)
            previous_feedback = workflow.Factory._retry_feedback(
                state_snapshot,
                "requirements",
                for_worker=True,
                store=factory.store,
                run_id=run_id,
                approved_input_sha256="a" * 64,
                expected_evidence_ids=["evc-" + "1" * 32],
            )
            retry_context = json.dumps(previous_feedback)
            self.assertIsNotNone(previous_feedback)
            self.assertEqual(previous_feedback["requirement_repair"]["attempt"], 3)
            for raw_text in (*self.candidate_texts.values(), *self.reviewer_texts.values()):
                self.assertNotIn(raw_text, retry_context)
            changed_catalog_context = workflow.Factory._retry_feedback(
                state_snapshot,
                "requirements",
                for_worker=True,
                store=factory.store,
                run_id=run_id,
                approved_input_sha256="a" * 64,
                expected_evidence_ids=["evc-" + "2" * 32],
            )
            self.assertNotIn("requirement_repair", changed_catalog_context)

            fourth_calls = []
            with self.assertRaisesRegex(StateError, "exhausted its 3-attempt budget"):
                factory.store.run_stage(
                    run_id,
                    "requirements",
                    lambda _state: fourth_calls.append("produce") or {},
                    lambda _artifact, _state: fourth_calls.append("review") or {},
                    retry_reason="review_feedback_applied",
                )
            self.assertEqual(fourth_calls, [])
            self.assertEqual(
                factory.store.load(run_id)["stages"]["requirements"]["attempts"],
                3,
            )
        finally:
            temporary.cleanup()

    def test_unidentified_block_stays_blocked_and_unknown_or_tampered_evidence_fails_closed(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            self._advance_prerequisites(factory, run_id)
            self._blocked_attempt(factory, run_id, 1, unidentified=True)
            status = factory.status(run_id)
            requirements = status["stages"]["requirements"]
            self.assertEqual(requirements["status"], "blocked")
            self.assertEqual(requirements["attempts"], 1)
            self.assertEqual(requirements["review"]["feedback_ids"], [])
            self.assertEqual(requirements["review"]["feedback_status"], "unidentified")
            self.assertEqual(requirements["review"]["verdict"], "BLOCK")

            with self.assertRaisesRegex(StateError, "Requirement repair evidence ID is invalid"):
                state.normalize_requirement_repair(
                    {
                        "input_sha256": "a" * 64,
                        "evidence_catalog_sha256": "b" * 64,
                        "evidence_ids": ["evc-" + "1" * 32],
                        "findings": [
                            {
                                "requirement_id": None,
                                "evidence_id": "evc-" + "2" * 32,
                                "gap_kind": "missing_behavior",
                            }
                        ],
                    }
                )

            evidence_table = state._REQUIREMENT_EVIDENCE_TABLE
            db = sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")
            try:
                payload = db.execute(
                    f"SELECT payload FROM {evidence_table} WHERE attempt = 1"
                ).fetchone()[0]
                tampered = json.loads(payload)
                tampered["requirements"][0]["text"] = "tampered candidate text"
                db.execute(
                    f"UPDATE {evidence_table} SET payload = ? WHERE attempt = 1",
                    (json.dumps(tampered, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()

            unavailable = factory.store.requirement_repair_context(
                run_id, factory.store.load_status(run_id)["stages"]["requirements"]["history"][0]
            )
            self.assertIsNotNone(unavailable)
            self.assertFalse(unavailable["available"])
            with self.assertRaisesRegex(StateError, "Requirement evidence integrity check failed"):
                factory.store.requirement_evidence(run_id, 1)

            cli_stdout = io.StringIO()
            cli_stderr = io.StringIO()
            with contextlib.redirect_stdout(cli_stdout), contextlib.redirect_stderr(cli_stderr):
                exit_code = cli.main(
                    [
                        "requirement-evidence",
                        "--repo",
                        str(factory.repo.root),
                        "--run",
                        run_id,
                        "--attempt",
                        "1",
                    ],
                    factory_factory=lambda *_args: factory,
                )
            self.assertNotEqual(exit_code, 0)
            self.assertEqual(cli_stdout.getvalue(), "")
            self.assertNotIn("tampered candidate text", cli_stderr.getvalue())
            self.assertNotIn(self.reviewer_texts[1], cli_stderr.getvalue())
        finally:
            temporary.cleanup()

    def test_missing_private_row_and_legacy_block_are_unavailable_through_status_and_cli(self):
        temporary, factory, run_id = make_factory([("BLOCK", "other", [])])
        try:
            self._advance_prerequisites(factory, run_id)
            self._blocked_attempt(factory, run_id, 1)
            table = state._REQUIREMENT_EVIDENCE_TABLE
            db = sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")
            try:
                db.execute(f"DELETE FROM {table} WHERE attempt = 1")
                db.commit()
            finally:
                db.close()

            history = factory.store.load_status(run_id)["stages"]["requirements"]["history"]
            missing_context = factory.store.requirement_repair_context(run_id, history[0])
            self.assertFalse(missing_context["available"])
            with self.assertRaisesRegex(StateError, "Requirement evidence integrity check failed"):
                factory.store.requirement_evidence(run_id, 1)
            self.assertIn(
                "not verified as available in private local storage",
                cli._safe_status(factory.status(run_id))["stop_gate"]["next_action"],
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exit_code = cli.main(
                    [
                        "requirement-evidence",
                        "--repo",
                        str(factory.repo.root),
                        "--run",
                        run_id,
                        "--attempt",
                        "1",
                    ],
                    factory_factory=lambda *_args: factory,
                )
            self.assertNotEqual(exit_code, 0)
            self.assertEqual(stdout.getvalue(), "")
            self.assertNotIn(self.candidate_texts[1], stderr.getvalue())
        finally:
            temporary.cleanup()

        legacy_temporary, legacy_factory, legacy_run_id = make_factory(
            [("BLOCK", "other", [])]
        )
        try:
            self._advance_prerequisites(legacy_factory, legacy_run_id)
            self._blocked_attempt(
                legacy_factory,
                legacy_run_id,
                1,
                include_repair=False,
            )
            legacy_history = legacy_factory.store.load_status(legacy_run_id)[
                "stages"
            ]["requirements"]["history"]
            self.assertNotIn("requirement_repair", legacy_history[0])
            legacy_context = legacy_factory.store.requirement_repair_context(
                legacy_run_id, legacy_history[0]
            )
            self.assertFalse(legacy_context["available"])
            with self.assertRaisesRegex(
                StateError, "Requirement evidence integrity check failed"
            ):
                legacy_factory.store.requirement_evidence(legacy_run_id, 1)
            legacy_stdout, legacy_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(legacy_stdout), contextlib.redirect_stderr(legacy_stderr):
                legacy_exit = cli.main(
                    [
                        "requirement-evidence",
                        "--repo",
                        str(legacy_factory.repo.root),
                        "--run",
                        legacy_run_id,
                        "--attempt",
                        "1",
                    ],
                    factory_factory=lambda *_args: legacy_factory,
                )
            self.assertNotEqual(legacy_exit, 0)
            self.assertEqual(legacy_stdout.getvalue(), "")
            self.assertNotIn(self.candidate_texts[1], legacy_stderr.getvalue())
        finally:
            legacy_temporary.cleanup()

    def test_scoped_requirement_evidence_status_guidance_requires_original_grant_and_recipe(self):
        with tempfile.TemporaryDirectory(prefix="factory-scoped-requirement-evidence-") as temp:
            root = Path(temp).resolve()
            (
                factory,
                run_id,
                recipe_path,
                grant_path,
                grant_value,
                recipe_value,
            ) = self._make_scoped_factory(root)
            self._advance_prerequisites(factory, run_id)
            self._blocked_attempt(factory, run_id, 1)

            status_stdout, status_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(status_stdout), contextlib.redirect_stderr(status_stderr):
                status_exit = cli.main(
                    ["status", "--repo", str(factory.repo.root), "--run", run_id],
                    factory_factory=lambda *_args: factory,
                )
            self.assertEqual(status_exit, 0, status_stderr.getvalue())
            action = json.loads(status_stdout.getvalue())["status"]["stop_gate"]["next_action"]
            self.assertIn('--recipe "<RECIPE>"', action)
            self.assertIn('--self-host-grant "<ABSOLUTE_GRANT>"', action)
            self.assertIn("original matching files", action)
            self.assertNotIn(str(recipe_path), action)
            self.assertNotIn(str(grant_path), action)
            self.assertNotIn(str(factory.repo.root), action)

            common_args = [
                "requirement-evidence",
                "--repo",
                str(factory.repo.root),
                "--run",
                run_id,
                "--attempt",
                "1",
            ]

            def run_cli(extra_args):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch("factory.self_host.is_isolated_runner", return_value=True),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = cli.main(
                        [*common_args, *extra_args],
                        factory_factory=lambda *_args, **_kwargs: factory,
                    )
                return code, stdout.getvalue(), stderr.getvalue()

            denied_code, denied_stdout, denied_stderr = run_cli([])
            self.assertNotEqual(denied_code, 0)
            self.assertEqual(denied_stdout, "")
            self.assertNotIn(self.candidate_texts[1], denied_stderr)

            matching_code, matching_stdout, matching_stderr = run_cli(
                [
                    "--recipe",
                    str(recipe_path),
                    "--self-host-grant",
                    str(grant_path),
                ]
            )
            self.assertEqual(matching_code, 0, matching_stderr)
            matching_result = json.loads(matching_stdout)
            self.assertEqual(
                matching_result["requirements"][0]["text"], self.candidate_texts[1]
            )

            stale_grant_value = {**grant_value, "base_revision": "0" * 40}
            stale_grant_path = root / "stale-grant.json"
            stale_grant_path.write_text(json.dumps(stale_grant_value), encoding="utf-8")
            stale_grant_path.chmod(0o600)
            stale_code, stale_stdout, stale_stderr = run_cli(
                [
                    "--recipe",
                    str(recipe_path),
                    "--self-host-grant",
                    str(stale_grant_path),
                ]
            )
            self.assertNotEqual(stale_code, 0)
            self.assertEqual(stale_stdout, "")
            self.assertNotIn(self.candidate_texts[1], stale_stderr)

            changed_recipe = {**recipe_value, "health_path": "/changed"}
            changed_recipe_path = root / "changed-recipe.json"
            changed_recipe_path.write_text(json.dumps(changed_recipe), encoding="utf-8")
            mismatched_code, mismatched_stdout, mismatched_stderr = run_cli(
                [
                    "--recipe",
                    str(changed_recipe_path),
                    "--self-host-grant",
                    str(grant_path),
                ]
            )
            self.assertNotEqual(mismatched_code, 0)
            self.assertEqual(mismatched_stdout, "")
            self.assertNotIn(self.candidate_texts[1], mismatched_stderr)

class PriorBlockAgents:
    """Analyze reviewer whose retry disposition of the prior BLOCK is scripted."""

    def __init__(self, rows, resolutions):
        self.rows = iter(rows)
        self.resolutions = iter(resolutions)
        self.calls = 0
        self.schemas = []
        self.data = []

    def respond(self, stage, role, instructions, data, schema):
        if (stage, role) != ("analyze", "reviewer"):
            raise AssertionError(f"unexpected agent call: {stage}/{role}")
        verdict, reason_code, feedback_ids = next(self.rows)
        self.calls += 1
        self.schemas.append(schema)
        self.data.append(copy.deepcopy(data))
        response = {
            "verdict": verdict,
            "evidence": [REVIEW_TEXT],
            "reason_code": reason_code,
            "feedback_ids": feedback_ids,
        }
        if "prior_block_resolution" in schema.get("properties", {}):
            resolution = next(self.resolutions)
            if resolution is not None:
                response["prior_block_resolution"] = resolution(data["prior_block_obligation"])
        return response, {
            "session_id": f"prior-block-review-{self.calls}",
            "requested_model": "codex-default",
            "requested_effort": "max",
        }


def _resolution(disposition, item_disposition, ids=None):
    def build(obligation):
        return {
            "reason_code": obligation["reason_code"],
            "disposition": disposition,
            "evidence": "current artifact evidence",
            "feedback": [
                {"id": identifier, "disposition": item_disposition, "evidence": "checked"}
                for identifier in (obligation["feedback_ids"] if ids is None else ids)
            ],
        }

    return build


class PriorBlockResolutionTests(unittest.TestCase):
    """A retry review must resolve every finding of the previous reviewer BLOCK."""

    def _factory(self, resolutions):
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)
        agents = PriorBlockAgents(
            [("BLOCK", "other", ["windows_paths"]), ("PASS", "none", [])], resolutions
        )
        factory.agents = agents
        # The blocked attempt differs from the retried artifact, as a real repair would.
        review_analyze(factory, run_id, fail_paths=True)
        return factory, run_id, agents

    def _retry(self, factory, run_id):
        before = factory.store.load(run_id)
        artifact = factory._produce(run_id, "analyze", before)
        return factory.store.run_stage(
            run_id,
            "analyze",
            lambda _state: artifact,
            lambda value, saved: factory._review("analyze", value, saved, run_id),
            retry_reason="review_feedback_applied",
        )

    def test_first_review_has_no_prior_block_obligation(self):
        _factory, _run_id, agents = self._factory([])
        self.assertNotIn("prior_block_resolution", agents.schemas[0]["properties"])
        self.assertNotIn("prior_block_obligation", agents.data[0])

    def test_retry_pass_with_every_prior_finding_cleared_is_recorded(self):
        factory, run_id, agents = self._factory([_resolution("resolved", "cleared")])
        self._retry(factory, run_id)
        saved = factory.store.load(run_id)
        self.assertEqual(saved["stages"]["analyze"]["status"], "passed")
        self.assertIn("prior_block_resolution", agents.schemas[1]["properties"])
        self.assertEqual(
            agents.data[1]["prior_block_obligation"],
            {"reason_code": "other", "feedback_ids": ["windows_paths"]},
        )
        audit = saved["reviews"]["analyze"]["prior_block_resolution"]
        self.assertEqual(audit["disposition"], "resolved")
        self.assertEqual(audit["feedback"], [{"id": "windows_paths", "disposition": "cleared"}])

    def test_retry_pass_cannot_skip_or_leave_prior_findings_open(self):
        cases = {
            "omitted": None,
            "unresolved_item": _resolution("resolved", "unresolved"),
            "unresolved_block": _resolution("unresolved", "cleared"),
            "missing_id": _resolution("resolved", "cleared", ids=[]),
            "foreign_id": _resolution("resolved", "cleared", ids=["other_id"]),
        }
        for name, resolution in cases.items():
            with self.subTest(case=name):
                factory, run_id, _agents = self._factory([resolution])
                with self.assertRaises(StateError) as raised:
                    self._retry(factory, run_id)
                self.assertNotIn("blocked by review", str(raised.exception))
                saved = factory.store.load(run_id)
                self.assertNotEqual(saved["stages"]["analyze"]["status"], "passed")
                self.assertNotEqual(
                    saved.get("reviews", {}).get("analyze", {}).get("verdict"), "PASS"
                )


class RejectedBlockTests(unittest.TestCase):
    """A review that breaks its contract but says BLOCK still blocks the artifact."""

    MARKER = "UNTRUSTED_REJECTED_BLOCK_TEXT"
    # Assembled here so that no credential-like text is stored in this file.
    SECRET = "gh" + "p_" + "A1b2C3d4" * 5

    def broken_responses(self):
        base = {
            "evidence": [self.MARKER],
            "reason_code": "other",
            "feedback_ids": ["windows_paths"],
        }
        return {
            "eleven_ids": {**base, "feedback_ids": ["windows_paths", *(f"x{i}" for i in range(10))]},
            "thirteen_evidence_items": {**base, "evidence": [self.MARKER] * (workflow.MAX_REQUIREMENTS + 1)},
            "long_evidence": {**base, "evidence": [self.MARKER + "x" * 500]},
            "secret_evidence": {**base, "evidence": [f"{self.MARKER} {self.SECRET}"]},
            "secret_id": {**base, "feedback_ids": ["windows_paths", self.SECRET]},
            "unknown_reason": {**base, "reason_code": self.MARKER},
            "extra_field": {**base, "note": self.MARKER},
            "missing_evidence": {k: v for k, v in base.items() if k != "evidence"},
        }

    def run_attempt(self, response, *, adapter=False, retry=None):
        """Run one analyze attempt with this response, then ``retry`` as the next review."""
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)
        data = []
        queue = [response, *([retry] if retry else [])]

        class Agents:
            def respond(_self, stage, role, instructions, payload, schema):
                data.append(copy.deepcopy(payload))
                answer = queue.pop(0)
                if callable(answer):
                    answer = answer(payload)
                if adapter:
                    return self.codex_respond(
                        temporary.name, answer, f"rejected-{len(data)}",
                        stage, role, instructions, payload, schema)
                return answer, {"session_id": f"rejected-{len(data)}"}

        factory.agents = Agents()
        attempt = PriorBlockCarryForwardTests._attempt
        with self.assertRaises(StateError) as raised:
            attempt(self, factory, run_id, violation="first")
        first = factory.store.load(run_id)
        if retry:
            entry = first["stages"]["analyze"]["history"][-1]
            attempt(self, factory, run_id, retry_reason=(
                "review_feedback_applied"
                if entry.get("feedback_ids") or entry.get("failed_check_ids")
                else "independent_evidence_added"))
        return str(raised.exception), first, factory.store.load(run_id), data

    @staticmethod
    def codex_respond(directory, answer, session, *request, said=(), written=None, failure=None, change=None):
        """``said`` are the messages in the events, ``written`` replaces the response file ("" for none),
        and ``change`` edits the event lines."""
        events = b"".join(
            json.dumps(event).encode() + b"\n"
            for event in (
                {"type": "thread.started", "thread_id": session},
                *({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(message)}}
                  for message in said),
                {"type": "turn.completed"},
            )
        )
        if change is not None:
            events = b"\n".join(change(events.splitlines())) + b"\n"

        def run_bounded(argv, **_kwargs):
            text = json.dumps(answer) if written is None else written
            if text:
                Path(argv[argv.index("-o") + 1]).write_text(text, encoding="utf-8")
            if failure is not None:
                failure.received = events
                raise failure
            return 0, events, b""

        with (
            patch.object(agents, "_minimal_environment", return_value=("codex", {"PATH": "/fixture"})),
            patch.object(agents, "_neutral_temp_dir",
                         side_effect=lambda: tempfile.TemporaryDirectory(dir=directory)),
            patch.object(agents, "_probe_codex_runtime",
                         return_value={"version": agents.SUPPORTED_CODEX_VERSION}),
            patch.object(agents, "_run_bounded", side_effect=run_bounded),
        ):
            return agents.CodexAgents(True).respond(*request)

    def assert_no_untrusted_text(self, value):
        text = json.dumps(value)
        self.assertNotIn(self.MARKER, text)
        self.assertNotIn(self.SECRET, text)

    def test_contract_breaking_block_is_recorded_and_binds_the_retry(self):
        def passing(payload):
            return {
                "verdict": "PASS", "evidence": ["checked"], "reason_code": "none", "feedback_ids": [],
                "prior_block_resolution": _prior_block_resolution(payload, "PASS"),
            }

        for adapter in (False, True):
            for name, fields in self.broken_responses().items():
                with self.subTest(case=name, adapter=adapter):
                    message, first, final, data = self.run_attempt(
                        {"verdict": "BLOCK", **fields}, adapter=adapter, retry=passing)
                    self.assertIn("blocked by review", message)
                    entry = first["stages"]["analyze"]["history"][-1]
                    self.assertEqual(entry["status"], "blocked")
                    self.assertEqual(entry["reviewer_verdict"], "BLOCK")
                    self.assertEqual(entry["reason_code"], "other")
                    self.assertEqual(entry["feedback_ids"], ["windows_paths"])
                    self.assertEqual(
                        data[1]["prior_block_obligation"],
                        {"reason_code": "other", "feedback_ids": ["windows_paths"]})
                    self.assertEqual(final["stages"]["analyze"]["status"], "passed")
                    self.assert_no_untrusted_text([first, final, data, message])

    def test_contract_breaking_pass_or_unreadable_verdict_is_still_refused(self):
        for name, fields in self.broken_responses().items():
            for verdict in ("PASS", None):
                for adapter in (False, True):
                    with self.subTest(case=name, verdict=verdict, adapter=adapter):
                        response = {**fields, "verdict": verdict}
                        if verdict == "PASS":
                            response["reason_code"] = (
                                "none" if fields["reason_code"] == "other" else fields["reason_code"])
                        message, saved, _final, _data = self.run_attempt(response, adapter=adapter)
                        self.assertNotIn("blocked by review", message)
                        self.assertEqual(
                            saved["stages"]["analyze"]["history"][-1]["status"], "failed")
                        self.assertNotIn("analyze", saved.get("reviews", {}))
                        self.assert_no_untrusted_text([saved, message])

    def test_a_block_in_another_form_is_recorded_without_its_reason(self):
        def passing(payload):
            return {
                "verdict": "PASS", "evidence": ["checked"], "reason_code": "none", "feedback_ids": [],
                "prior_block_resolution": _prior_block_resolution(payload, "PASS"),
            }

        block = {"verdict": "BLOCK", "evidence": [self.MARKER], "reason_code": "other",
                 "feedback_ids": ["windows_paths"]}
        for name, response in {
            "lower case": {**block, "verdict": "block"}, "list": {**block, "verdict": ["BLOCK"]},
            "inside an object": {"review": block}, "JSON text": json.dumps(block),
        }.items():
            for adapter in (False, True):
                with self.subTest(case=name, adapter=adapter):
                    message, first, final, data = self.run_attempt(response, adapter=adapter, retry=passing)
                    self.assertIn("blocked by review", message)
                    entry = first["stages"]["analyze"]["history"][-1]
                    self.assertEqual((entry["status"], entry["reviewer_verdict"], entry["feedback_ids"]),
                                     ("blocked", "BLOCK", []))
                    self.assertEqual(data[1]["prior_block_obligation"], {"reason_code": "other", "feedback_ids": []})
                    self.assertEqual(final["stages"]["analyze"]["status"], "passed")
                    self.assert_no_untrusted_text([first, final, data, message])

    def test_a_block_received_before_a_timeout_is_recorded(self):
        def timed_out(payload):
            error = agents.AgentTimeoutError("fixed")
            error.refused_block = {"session_id": "timed-out-session"}
            raise error

        message, first, _final, _data = self.run_attempt(timed_out)
        self.assertIn("blocked by review", message)
        entry = first["stages"]["analyze"]["history"][-1]
        self.assertEqual((entry["status"], entry["reviewer_verdict"]), ("blocked", "BLOCK"))

    def test_an_interrupt_after_codex_ended_still_names_the_block(self):
        answer = {"verdict": "BLOCK", "evidence": ["gap"], "reason_code": "other", "feedback_ids": []}
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(KeyboardInterrupt) as caught, \
                patch.object(agents, "make_call_record", side_effect=KeyboardInterrupt):
            self.codex_respond(directory, answer, "codex-session", "analyze", "reviewer", "Review.", {},
                               workflow._REVIEW_SCHEMA)
        self.assertIsNotNone(getattr(caught.exception, "refused_block", None))

    def test_a_codex_answer_too_long_to_read_is_unknown(self):
        answer = {"verdict": "BLOCK", "evidence": ["x" * 200], "reason_code": "other", "feedback_ids": []}
        for limit, named in ((100, False), (1_000, True)):
            with self.subTest(limit), tempfile.TemporaryDirectory() as directory, \
                    patch.object(agents, "MAX_RESPONSE_BYTES", 50), \
                    patch.object(agents, "MAX_CLAUDE_EVENT_BYTES", limit), \
                    self.assertRaises(agents.AgentError) as caught:
                self.codex_respond(directory, answer, "codex-session", "analyze", "reviewer", "Review.", {},
                                   workflow._REVIEW_SCHEMA)
            self.assertEqual(
                (caught.exception.refused_block is not None, caught.exception.unread_output), (named, not named))

    def codex_failure(self, **options):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(agents.AgentError) as caught:
            self.codex_respond(directory, None, "codex-session", "analyze", "reviewer", "Review.", {},
                               workflow._REVIEW_SCHEMA, **options)
        return caught.exception.refused_block is not None, caught.exception.unread_output

    def test_a_codex_block_in_the_events_counts_when_the_response_file_does_not(self):
        block = {"verdict": "BLOCK", "evidence": ["gap"], "reason_code": "other", "feedback_ids": []}
        for name, written in (("no file", ""), ("not JSON", '{"verdict": "BL'), ("another shape", "{}")):
            with self.subTest(name):
                self.assertTrue(self.codex_failure(said=[block], written=written)[0])
        with self.subTest("a failed call with a half-written file"):
            self.assertTrue(self.codex_failure(
                said=[block], written='{"verdict": "BL', failure=agents.AgentTimeoutError("fixed"))[0])

    def test_a_codex_review_without_a_response_file_is_unknown(self):
        passed = {"verdict": "PASS", "evidence": ["ok"], "reason_code": "none", "feedback_ids": []}
        for said in ([], [passed]):
            with self.subTest(said=said):
                self.assertEqual(self.codex_failure(said=said, written=""), (False, True))

    def test_a_codex_turn_that_completed_without_any_answer_is_unknown(self):
        for change, unread in ((None, True), (lambda lines: lines[:1], False)):
            with self.subTest(unread=unread):
                self.assertEqual(self.codex_failure(
                    written="", failure=agents.AgentError("fixed"), change=change), (False, unread))

    def test_a_block_in_a_codex_answer_that_is_not_json_is_named(self):
        for text, named in (('{"verdict": "BLOCK", "evidence": ["ga', True), ('{"verdict" : "block"', True),
                            ('{"verdict": "PASS", "evidence": ["ga', False), ("not a BLOCK", False)):
            with self.subTest(text):
                self.assertEqual(self.codex_failure(written=text), (named, False))

    def test_a_broken_codex_event_line_hides_no_block(self):
        block = {"verdict": "BLOCK", "evidence": ["gap"], "reason_code": "other", "feedback_ids": []}
        passed = {"verdict": "PASS", "evidence": ["ok"], "reason_code": "none", "feedback_ids": []}
        for name, broken in (("invalid JSON", b"{broken"), ("cut", b'{"type":"item.completed","item":{"type":"ag'),
                             ("not UTF-8", b'{"a":"\xff"}')):
            for place, said, change, expected in (
                ("before a BLOCK", block, lambda e: [e[0], broken, *e[1:]], (True, False)),
                ("after a BLOCK", block, lambda e: [*e, broken], (True, False)),
                ("in place of the answer", block, lambda e: [e[0], broken, e[2]], (False, True)),
                ("beside a PASS", passed, lambda e: [e[0], broken, *e[1:]], (False, True)),
                ("in place of the session start", block, lambda e: [broken, *e[1:]], (False, True)),
            ):
                for failure in (None, agents.AgentTimeoutError("fixed")):
                    with self.subTest(name, place=place, failed=failure is not None):
                        self.assertEqual(self.codex_failure(
                            said=[said], written="", failure=failure, change=change), expected)

    def test_a_codex_block_without_one_valid_session_identity_is_unknown(self):
        block = {"verdict": "BLOCK", "evidence": ["gap"], "reason_code": "other", "feedback_ids": []}
        passed = {**block, "verdict": "PASS", "reason_code": "none"}
        tool = b'{"type":"item.completed","item":{"type":"command_execution","command":"ls"}}'
        for name, change in (
            ("none", lambda e: e[1:]), ("two", lambda e: [e[0], *e]),
            ("empty", lambda e: [b'{"type":"thread.started","thread_id":""}', *e[1:]]),
        ):
            for failed in (False, True):
                with self.subTest(name, failed=failed):
                    for said, text, expected in (
                        ([block], json.dumps(block), (False, True)), ([block], "", (False, True)),
                        ([], json.dumps(block), (False, True)), ([passed], json.dumps(passed), (False, False)),
                    ):
                        self.assertEqual(self.codex_failure(
                            said=said, written=text, change=change,
                            failure=agents.AgentTimeoutError("fixed") if failed else None), expected)
                    # A session that was not isolated is still no source of a verdict.
                    self.assertEqual(self.codex_failure(
                        said=[block], written=json.dumps(block),
                        failure=agents.AgentTimeoutError("fixed") if failed else None,
                        change=lambda e: [*change(e), tool]), (False, False))

    def test_a_codex_review_with_too_many_event_lines_is_unknown(self):
        block = {"verdict": "BLOCK", "evidence": ["gap"], "reason_code": "other", "feedback_ids": []}
        for failure in (None, agents.AgentTimeoutError("fixed")):
            with self.subTest(failure=failure), patch.object(agents, "MAX_EVENT_LINES", 2):
                self.assertEqual(self.codex_failure(said=[block], failure=failure), (False, True))

    def test_an_interrupt_after_a_block_stays_an_interrupt(self):
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)

        class Agents:
            def respond(_self, *_request):
                error = KeyboardInterrupt()
                error.refused_block = {"session_id": "interrupted-session"}
                raise error

        factory.agents = Agents()
        with self.assertRaises(KeyboardInterrupt):
            PriorBlockCarryForwardTests._attempt(self, factory, run_id, violation="first")
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["history"][-1]["status"], "interrupted")

    def test_a_block_with_a_lone_surrogate_is_recorded(self):
        for adapter in (False, True):
            with self.subTest(adapter=adapter):
                message, first, _final, _data = self.run_attempt(
                    {"verdict": "BLOCK", "evidence": ["x\ud800"], "reason_code": "other",
                     "feedback_ids": ["windows_paths"]}, adapter=adapter)
                self.assertIn("blocked by review", message)
                self.assertEqual(first["stages"]["analyze"]["history"][-1]["feedback_ids"], ["windows_paths"])

    def test_block_with_a_broken_prior_block_resolution_is_recorded(self):
        for name, resolution in {
            "omitted": None,
            "wrong_reason": lambda o: {**_resolution("unresolved", "unresolved")(o), "reason_code": "wrong"},
            "missing_id": _resolution("unresolved", "unresolved", ids=[]),
            "contradiction": _resolution("resolved", "confirmed"),
        }.items():
            with self.subTest(case=name):
                temporary, factory, run_id = make_factory([])
                self.addCleanup(temporary.cleanup)
                fixture = PriorBlockAgents(
                    [
                        ("BLOCK", "other", ["windows_paths"]),
                        ("BLOCK", "other", ["pinned_revision"]),
                        ("PASS", "none", []),
                    ],
                    [resolution, _resolution("resolved", "cleared")],
                )
                factory.agents = fixture
                attempt = PriorBlockCarryForwardTests._attempt
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    attempt(self, factory, run_id, violation="first")
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    attempt(self, factory, run_id, violation="second",
                            retry_reason="review_feedback_applied")
                saved = factory.store.load(run_id)
                self.assertNotIn("prior_block_resolution", saved["reviews"]["analyze"])
                attempt(self, factory, run_id, retry_reason="review_feedback_applied")
                self.assertEqual(
                    fixture.data[2]["prior_block_obligation"]["feedback_ids"],
                    ["windows_paths", "pinned_revision"])

    def run_reason_sequence(self, first, second, *, adapter=False, third_reason=None):
        """BLOCK with ``first``, BLOCK with ``second``, then PASS; return the state and requests."""
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)
        data = []

        def passing(payload):
            resolution = _prior_block_resolution(payload, "PASS")
            if third_reason is not None:
                resolution["reason_code"] = third_reason
            return {
                "verdict": "PASS", "evidence": ["checked"], "reason_code": "none", "feedback_ids": [],
                "prior_block_resolution": resolution,
            }

        queue = [first, second, passing]

        class Agents:
            def respond(_self, stage, role, instructions, payload, schema):
                data.append(copy.deepcopy(payload))
                answer = queue.pop(0)
                answer = answer(payload) if callable(answer) else answer
                if adapter:
                    return self.codex_respond(
                        temporary.name, answer, f"reason-{len(data)}",
                        stage, role, instructions, payload, schema)
                return answer, {"session_id": f"reason-{len(data)}"}

        factory.agents = Agents()
        attempt = PriorBlockCarryForwardTests._attempt
        for violation, retry_reason in (("first", None), ("second", "independent_evidence_added")):
            with self.assertRaisesRegex(StateError, "blocked by review"):
                attempt(self, factory, run_id, violation=violation, retry_reason=retry_reason)
        try:
            attempt(self, factory, run_id, retry_reason="independent_evidence_added")
        except StateError:
            pass
        return factory.store.load(run_id), data

    NO_IDS = {"verdict": "BLOCK", "evidence": ["e"], "reason_code": "insufficient_context", "feedback_ids": []}

    def test_block_without_a_known_reason_keeps_the_earlier_reason(self):
        base = {**self.NO_IDS, "evidence": [self.MARKER]}
        cases = {
            "unknown": {**base, "reason_code": self.MARKER},
            "missing": {k: v for k, v in base.items() if k != "reason_code"},
            "none": {**base, "reason_code": "none"},
            "unknown_with_id": {**base, "reason_code": self.MARKER, "feedback_ids": ["windows_paths"]},
        }
        for adapter in (False, True):
            for name, second in cases.items():
                with self.subTest(case=name, adapter=adapter):
                    saved, data = self.run_reason_sequence(self.NO_IDS, second, adapter=adapter)
                    self.assertEqual(
                        data[2]["prior_block_obligation"],
                        {"reason_code": "insufficient_context", "feedback_ids": second["feedback_ids"]})
                    # The kept reason must not turn the cited ID into an evidence request.
                    self.assertEqual(len(data), 3)
                    self.assertEqual(saved["stages"]["analyze"]["status"], "passed")
                    self.assert_no_untrusted_text([saved, data])

    def test_known_other_reason_still_replaces_the_earlier_reason(self):
        for name, extra in (("valid", {}), ("broken", {"note": self.MARKER})):
            with self.subTest(case=name):
                _saved, data = self.run_reason_sequence(
                    self.NO_IDS, {**self.NO_IDS, "reason_code": "other", **extra})
                self.assertEqual(data[2]["prior_block_obligation"]["reason_code"], "other")

    def test_pass_must_resolve_the_kept_reason(self):
        saved, _data = self.run_reason_sequence(
            self.NO_IDS, {**self.NO_IDS, "reason_code": self.MARKER}, third_reason="other")
        self.assertEqual(saved["stages"]["analyze"]["status"], "failed")
        self.assertNotIn("analyze", saved.get("reviews", {}))


class PriorBlockCarryForwardTests(unittest.TestCase):
    """The retry obligation comes from durable history, not the transient current review."""

    def _attempt(self, factory, run_id, *, violation=None, retry_reason=None):
        before = factory.store.load(run_id)
        artifact = factory._produce(run_id, "analyze", before)
        if violation is not None:
            artifact["path_validation"].update(
                valid=False, violations=[{"path": violation, "reason": "unsafe"}]
            )
        return factory.store.run_stage(
            run_id,
            "analyze",
            lambda _state: artifact,
            lambda value, saved: factory._review("analyze", value, saved, run_id),
            retry_reason=retry_reason,
        )

    def test_obligation_carries_every_earlier_reviewer_block(self):
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)

        def unresolved(obligation):
            return _resolution("unresolved", "unresolved")(obligation)

        agents = PriorBlockAgents(
            [
                ("BLOCK", "other", ["windows_paths"]),
                ("BLOCK", "other", ["pinned_revision"]),
                ("PASS", "none", []),
            ],
            [unresolved, _resolution("resolved", "cleared")],
        )
        factory.agents = agents
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self._attempt(factory, run_id, violation="first")
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self._attempt(
                factory, run_id, violation="second", retry_reason="review_feedback_applied"
            )
        self._attempt(factory, run_id, retry_reason="review_feedback_applied")
        self.assertEqual(
            agents.data[1]["prior_block_obligation"]["feedback_ids"], ["windows_paths"]
        )
        # The third reviewer must still answer for the first reviewer's finding.
        self.assertEqual(
            agents.data[2]["prior_block_obligation"]["feedback_ids"],
            ["windows_paths", "pinned_revision"],
        )
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["status"], "passed")

    def test_obligation_survives_an_intervening_failed_attempt(self):
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)
        agents = PriorBlockAgents(
            [
                ("BLOCK", "other", ["windows_paths"]),
                ("PASS", "none", []),
                ("PASS", "none", []),
            ],
            [None, _resolution("resolved", "cleared")],
        )
        factory.agents = agents
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self._attempt(factory, run_id, violation="first")
        # The second reviewer omits the resolution, so that attempt fails and the
        # current review is cleared from state.
        with self.assertRaises(StateError) as raised:
            self._attempt(factory, run_id, retry_reason="review_feedback_applied")
        self.assertNotIn("blocked by review", str(raised.exception))
        self.assertNotIn("analyze", factory.store.load(run_id).get("reviews", {}))
        self._attempt(factory, run_id, retry_reason="independent_evidence_added")
        self.assertEqual(
            agents.data[2]["prior_block_obligation"],
            {"reason_code": "other", "feedback_ids": ["windows_paths"]},
        )
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["status"], "passed")

    def test_retry_of_a_legacy_format_block_must_resolve_its_review_ids(self):
        temporary, factory, run_id = make_factory([])
        self.addCleanup(temporary.cleanup)
        agents = PriorBlockAgents(
            [("BLOCK", "other", ["windows_paths"]), ("PASS", "none", [])],
            [_resolution("resolved", "cleared")],
        )
        factory.agents = agents
        # Only the reviewer blocks this attempt; its deterministic checks pass.
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self._attempt(factory, run_id)
        # Rewrite the blocked row in the legacy format, which predates the
        # review-history fields; the digest-matched review keeps its IDs.
        saved = factory.store.load(run_id)
        row = saved["stages"]["analyze"]["history"][-1]
        for field in state._REVIEW_HISTORY_FIELDS | state._REVIEW_HISTORY_EXTENDED_FIELDS:
            row.pop(field, None)
        review = saved["reviews"]["analyze"]
        for field in state._REVIEW_METADATA_MARKERS | state._REVIEW_HISTORY_EXTENDED_FIELDS:
            review.pop(field, None)
        self.assertEqual(review["feedback_ids"], ["windows_paths"])
        row["review_sha256"] = state._digest(review)
        database = factory.store.run_dir(run_id) / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            state.Store._write_state(connection, saved)
            connection.commit()
        self.assertNotIn("feedback_ids", factory.store.load(run_id)["stages"]["analyze"]["history"][-1])

        # The retry changes the artifact; only the obligation it receives matters.
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self._attempt(
                factory, run_id, violation="second", retry_reason="independent_evidence_added"
            )
        self.assertEqual(
            agents.data[1]["prior_block_obligation"],
            {"reason_code": "other", "feedback_ids": ["windows_paths"]},
        )

    @staticmethod
    def _legacy_history(*, preserved):
        review_digest = "a" * 64
        blocked = {
            "attempt": 1,
            "status": "blocked",
            "artifact_sha256": "b" * 64,
            "review_sha256": review_digest,
            # A legacy row: no reviewer_verdict, reason_code or feedback_ids.
        }
        running = {"attempt": 2, "status": "running"}
        if preserved:
            running["prior_block"] = {
                "attempt": 1,
                "review_sha256": review_digest,
                "reason_code": "insufficient_context",
                "feedback_ids": ["windows_paths"],
                "failed_check_ids": [],
            }
        return {"stages": {"analyze": {"history": [blocked, running]}}}

    def test_legacy_block_ids_are_recovered_from_the_preserved_prior_block(self):
        self.assertEqual(
            workflow._prior_block_obligation(self._legacy_history(preserved=True), "analyze"),
            {"reason_code": "insufficient_context", "feedback_ids": ["windows_paths"]},
        )

    def test_first_retry_recovers_legacy_block_ids_from_the_matching_review(self):
        legacy = self._legacy_history(preserved=False)
        review = {"verdict": "BLOCK", "reason_code": "other", "feedback_ids": ["windows_paths"]}
        legacy["stages"]["analyze"]["history"].pop()
        legacy["stages"]["analyze"]["history"][0]["review_sha256"] = state._digest(review)
        legacy["reviews"] = {"analyze": review}
        self.assertEqual(
            workflow._prior_block_obligation(legacy, "analyze"),
            {"reason_code": "other", "feedback_ids": ["windows_paths"]},
        )
        # A review that does not match the blocked row's digest is not evidence.
        legacy["reviews"]["analyze"] = dict(review, feedback_ids=["other_id"])
        with self.assertRaisesRegex(StateError, "cannot be reconstructed"):
            workflow._prior_block_obligation(legacy, "analyze")

    def test_unreconstructable_legacy_block_fails_closed(self):
        with self.assertRaisesRegex(StateError, "cannot be reconstructed"):
            workflow._prior_block_obligation(self._legacy_history(preserved=False), "analyze")

    def test_recorded_empty_block_ids_stay_an_unidentified_obligation(self):
        history = self._legacy_history(preserved=False)
        history["stages"]["analyze"]["history"][0].update(
            reviewer_verdict="BLOCK", reason_code="other", feedback_ids=[]
        )
        self.assertEqual(
            workflow._prior_block_obligation(history, "analyze"),
            {"reason_code": "other", "feedback_ids": []},
        )


if __name__ == "__main__":
    unittest.main()
