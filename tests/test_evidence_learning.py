"""Offline regression coverage for operator-approved evidence prefetch."""

from __future__ import annotations

import argparse
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import evidence_learning, sources, workflow
from factory.sources import Repository
from factory.state import StateError
from factory.workflow import Factory
from test_analysis_full_source import _git, _make_repo


_REPOSITORY = "example/project"
_TARGET = "z-reference.md"
_SUPPLEMENTAL = "zz-supplemental.md"


def _analysis_artifact(repo: Repository):
    artifact = sources.analyze(repo, repo.revision)
    artifact.update(
        {
            "path_validation": sources.validate_committed_paths(repo, repo.revision),
            "producer": {"kind": "deterministic_source", "operation": "analyze"},
        }
    )
    return artifact


def _review(verdict: str, reason: str, feedback_ids: list[str] | None = None):
    return {
        "verdict": verdict,
        "evidence": ["Pinned evidence was reviewed."],
        "reason_code": reason,
        "feedback_ids": feedback_ids or [],
    }


class ScriptedAgent:
    def __init__(
        self,
        run_label: str,
        *,
        target_path: str | None = None,
        expect_prefetch: bool = False,
        followup_after_prefetch: str | None = None,
    ):
        self.run_label = run_label
        self.target_path = target_path
        self.expect_prefetch = expect_prefetch
        self.followup_after_prefetch = followup_after_prefetch
        self.calls: list[dict] = []

    def respond(self, stage, role, instructions, data, schema):
        if role != "reviewer" or stage != "analyze":
            raise AssertionError(f"Unexpected {role} response for {stage}")
        self.calls.append(data)
        call_number = len(self.calls)
        prerequisites = data["prerequisites"]
        context = prerequisites["pinned_source_files"]
        target = next((item for item in context if item["path"] == self.target_path), None)
        if self.expect_prefetch:
            if call_number == 1:
                if not isinstance(target, dict) or not isinstance(target.get("content"), str):
                    raise AssertionError(
                        "The first analyze review did not receive the approved whole file: "
                        f"call={call_number}, target={target}, prefetch={prerequisites.get('learned_source_prefetch')}, "
                        f"catalog_paths={[item.get('path') for item in prerequisites.get('available_source_evidence', [])]}"
                    )
                if "learned_source_prefetch" not in prerequisites:
                    raise AssertionError("The learned prefetch audit is missing")
            if call_number == 1 and self.followup_after_prefetch is not None:
                candidate = next(
                    (
                        item
                        for item in prerequisites["available_source_evidence"]
                        if item["path"] == self.followup_after_prefetch
                    ),
                    None,
                )
                if candidate is None:
                    raise AssertionError("Follow-up request path is absent from current catalog")
                return _review("BLOCK", "insufficient_context", [candidate["id"]]), self._session(call_number)
            if call_number == 2 and self.followup_after_prefetch is not None:
                supplemental = next(
                    (item for item in context if item.get("path") == self.followup_after_prefetch),
                    None,
                )
                if not isinstance(supplemental, dict) or not isinstance(supplemental.get("content"), str):
                    raise AssertionError("The ordinary evidence retry did not add the requested file")
            return _review("PASS", "none"), self._session(call_number)
        if self.target_path is not None and call_number == 1:
            if isinstance(target, dict) and isinstance(target.get("content"), str):
                raise AssertionError("The unapproved initial prompt already included the target file")
            candidate = next(
                (item for item in prerequisites["available_source_evidence"] if item["path"] == self.target_path),
                None,
            )
            if candidate is None:
                raise AssertionError("The target path is not in the current bounded evidence catalog")
            return _review("BLOCK", "insufficient_context", [candidate["id"]]), self._session(call_number)
        if self.target_path is not None and call_number == 2:
            if not isinstance(target, dict) or not isinstance(target.get("content"), str):
                raise AssertionError("The existing retry did not add the requested pinned file")
        return _review("PASS", "none"), self._session(call_number)

    def _session(self, call_number: int):
        return {
            "session_id": f"synthetic-{self.run_label}-{call_number}",
            "requested_model": "codex-default",
            "requested_effort": "max",
        }


class EvidenceLearningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="factory-evidence-learning-")
        cls.root = Path(cls.temporary.name)
        files = {
            f"{chr(ord('a') + index)}-source-{index:02}.md": f"Source document {index:02}\n" + "x" * 31_000
            for index in range(7)
        }
        files["h-large-omission.md"] = "Unrelated large source\n" + "h" * 80_000
        files[_TARGET] = "Reference document\n" + "z" * 15_000
        files[_SUPPLEMENTAL] = "Supplemental companion\n" + "q" * 1_000
        cls.repo = _make_repo(cls.root / "repo", files)
        _git(cls.repo.root, "remote", "add", "origin", "https://github.com/example/project.git")
        cls.positive_ids: list[str] = []
        for index in range(5):
            if index:
                (cls.repo.root / "revision-marker.txt").write_text(
                    f"pinned-positive-{index}\n", encoding="utf-8"
                )
                _git(cls.repo.root, "add", "revision-marker.txt")
                _git(cls.repo.root, "commit", "-m", f"positive pinned input {index}")
            repo = Repository(cls.repo.root)
            agent = ScriptedAgent(f"positive-{index}", target_path=_TARGET)
            factory = Factory(repo, agent)
            run_id = factory.new_run()
            factory.store.bind_issue(
                run_id,
                {
                    "number": 120 + index,
                    "title": "Billing reconciliation calculation behavior h-large-omission.md",
                    "body": f"Please inspect related implementation case {index}.",
                    "state": "OPEN",
                    "url": f"https://github.com/{_REPOSITORY}/issues/{120 + index}",
                    "repository": _REPOSITORY,
                    "source_kind": "github_read_only",
                },
            )
            factory.run_stage(run_id, "analyze")
            cls.positive_ids.append(run_id)

        for index in range(2):
            (cls.repo.root / "revision-marker.txt").write_text(
                f"pinned-control-{index}\n", encoding="utf-8"
            )
            _git(cls.repo.root, "add", "revision-marker.txt")
            _git(cls.repo.root, "commit", "-m", f"ordinary control input {index}")
            repo = Repository(cls.repo.root)
            agent = ScriptedAgent(f"control-{index}")
            factory = Factory(repo, agent)
            run_id = factory.new_run()
            factory.store.bind_issue(
                run_id,
                {
                    "number": 220 + index,
                    "title": "Adjust footer typography",
                    "body": "Review ordinary page styling.",
                    "state": "OPEN",
                    "url": f"https://github.com/{_REPOSITORY}/issues/{220 + index}",
                    "repository": _REPOSITORY,
                    "source_kind": "github_read_only",
                },
            )
            factory.run_stage(run_id, "analyze")
        cls.repo = Repository(cls.repo.root)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        self.policy_dir = self.root / f"private-{self.id().rsplit('.', 1)[-1]}"

    def _cli_args(self, **values):
        return argparse.Namespace(
            repo=str(self.repo.root),
            policy_dir=self.policy_dir,
            **values,
        )

    def _build_approved_policy(self):
        positives, controls = evidence_learning._collect_observations(self.repo)
        self.assertEqual(len(positives), 5)
        self.assertEqual(len(controls), 2)
        policy, report = evidence_learning._evaluate_candidate(self.repo, positives, controls)
        self.assertIsNotNone(policy)
        self.assertEqual(report["heldout_true_positive_count"], 2)
        self.assertEqual(report["controls_without_match_count"], 2)
        self.assertEqual(policy["prefetch_paths"], [_TARGET])
        self.assertEqual(len(policy["training_input_sha256"]), 3)
        self.assertEqual(len(policy["holdout_input_sha256"]), 2)
        return policy, report

    def test_a_run_recorded_with_the_previous_ranking_still_replays(self):
        run_id = self.positive_ids[-1]
        state = Factory(self.repo, ScriptedAgent("replay")).store.load(run_id)
        self.assertIsNotNone(evidence_learning._positive_observation(self.repo, run_id, state))
        original = workflow._source_context

        def changed_ranking(*args, **kwargs):
            context = original(*args, **kwargs)
            if kwargs.get("previous_ranking") or kwargs.get("preferred_paths") is not None:
                return context
            return context[1:]

        with patch.object(workflow, "_source_context", side_effect=changed_ranking):
            self.assertIsNotNone(evidence_learning._positive_observation(self.repo, run_id, state))

    def test_previous_ranking_is_replayed_when_the_current_one_fails_a_later_check(self):
        run_id = self.positive_ids[-1]
        state = Factory(self.repo, ScriptedAgent("replay")).store.load(run_id)
        original = Factory._analysis_retry_source_view
        calls = []

        def first_view_differs(*args, **kwargs):
            sources_view, displaced, omitted = original(*args, **kwargs)
            calls.append(kwargs.get("previous_ranking"))
            if len(calls) == 1:
                sources_view = [{**item, "content": None} for item in sources_view or []]
            return sources_view, displaced, omitted

        with patch.object(Factory, "_analysis_retry_source_view", new=first_view_differs):
            self.assertIsNotNone(evidence_learning._positive_observation(self.repo, run_id, state))
        self.assertEqual(calls, [False, True])

    def test_previous_ranking_is_replayed_when_the_current_one_cannot_be_built(self):
        run_id = self.positive_ids[-1]
        state = Factory(self.repo, ScriptedAgent("replay")).store.load(run_id)
        original = workflow._source_context

        def current_ranking_fails(*args, **kwargs):
            if not kwargs.get("previous_ranking") and kwargs.get("preferred_paths") is None:
                raise workflow.WorkflowError("the current ranking cannot be built")
            return original(*args, **kwargs)

        with patch.object(workflow, "_source_context", side_effect=current_ranking_fails):
            self.assertIsNotNone(evidence_learning._positive_observation(self.repo, run_id, state))

    def test_valid_store_runs_holdout_controls_approval_and_prefetch(self):
        policy, report = self._build_approved_policy()
        positives, _controls = evidence_learning._collect_observations(self.repo)
        heldout = {
            item.input_sha256: item
            for item in positives
            if item.input_sha256 in policy["holdout_input_sha256"]
        }
        self.assertEqual(len(heldout), 2)
        for observation in heldout.values():
            baseline_by_path = {item["path"]: item for item in observation.initial_sources}
            self.assertIsNone(baseline_by_path.get(_TARGET))
            self.assertTrue(any(item.get("content") is None for item in observation.initial_sources))
            updated, audit, displaced = evidence_learning._prefetch_context(
                self.repo,
                observation.run_id,
                observation.issue,
                observation.artifact,
                observation.initial_sources,
                observation.catalog,
                policy,
                evidence_learning._digest(policy),
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit["included_source_evidence"][0]["path"], _TARGET)
            self.assertTrue(displaced)
            old_full = {
                item["path"]: item["content"]
                for item in observation.initial_sources
                if isinstance(item.get("content"), str)
            }
            old_omissions = {
                item["path"]
                for item in observation.initial_sources
                if item.get("content") is None
            }
            new_by_path = {item["path"]: item for item in updated}
            self.assertTrue(
                all(new_by_path[path]["content"] == content for path, content in old_full.items())
            )
            self.assertEqual(new_by_path[_TARGET]["content"], "Reference document\n" + "z" * 15_000)
            self.assertLessEqual(len(updated), workflow.MAX_CONTEXT_FILES)
            self.assertLessEqual(
                len(workflow._json_text(updated).encode("utf-8")),
                workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
            )
            self.assertIn(displaced[0]["path"], old_omissions)
            self.assertNotEqual(displaced[0]["path"], _TARGET)
            self.assertIsNone(displaced[0]["content"])
            self.assertEqual(displaced[0]["omission_reason"], "serialized_source_context_byte_limit")

        proposed = evidence_learning._command_propose(
            self._cli_args(proposer="Training Operator")
        )
        self.assertEqual(proposed["status"], "proposed")
        self.assertTrue((self.policy_dir / "proposal.json").is_file())
        self.assertFalse((self.policy_dir / "active.json").exists())
        proposal_file = self.policy_dir / "proposal.json"
        saved_proposal = evidence_learning._read_private_json(self.policy_dir, "proposal.json")
        self.assertEqual(saved_proposal["source_repo_path"], str(self.repo.root.resolve()))
        self.assertEqual(saved_proposal["source_origin_repository"], _REPOSITORY)
        forged = copy.deepcopy(saved_proposal)
        forged["replay"].pop("training_input_sha256")
        evidence_learning._write_private_json(self.policy_dir, "proposal.json", forged)
        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Independent Operator",
                    policy_sha256=proposed["policy_sha256"],
                    repository=_REPOSITORY,
                )
            )
        evidence_learning._write_private_json(self.policy_dir, "proposal.json", saved_proposal)
        substituted = copy.deepcopy(saved_proposal)
        substituted["source_repo_path"] = str(self.root / "different-repository")
        evidence_learning._write_private_json(self.policy_dir, "proposal.json", substituted)
        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Independent Operator",
                    policy_sha256=proposed["policy_sha256"],
                    repository=_REPOSITORY,
                )
            )
        evidence_learning._write_private_json(self.policy_dir, "proposal.json", saved_proposal)

        repo = Repository(self.repo.root)
        ordinary_agent = ScriptedAgent("ordinary-byte-control")
        ordinary_factory = Factory(repo, ordinary_agent)
        ordinary_run = ordinary_factory.new_run()
        ordinary_factory.store.bind_issue(
            ordinary_run,
            {
                "number": 334,
                "title": "Adjust footer typography",
                "body": "An unrelated routine request.",
                "state": "OPEN",
                "url": f"https://github.com/{_REPOSITORY}/issues/334",
                "repository": _REPOSITORY,
                "source_kind": "github_read_only",
            },
        )
        ordinary_state = ordinary_factory.store.load(ordinary_run)
        ordinary_artifact = _analysis_artifact(repo)
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            ordinary_factory._review_once("analyze", ordinary_artifact, ordinary_state, ordinary_run)
        baseline_prompt = ordinary_agent.calls[-1]

        # A new valid Store.load control after proposal creation makes that proposal stale.
        extra_agent = ScriptedAgent("new-control-after-proposal")
        extra_factory = Factory(repo, extra_agent)
        extra_run = extra_factory.new_run()
        extra_factory.store.bind_issue(
            extra_run,
            {
                "number": 335,
                "title": "Refine mobile spacing",
                "body": "An unrelated layout adjustment.",
                "state": "OPEN",
                "url": f"https://github.com/{_REPOSITORY}/issues/335",
                "repository": _REPOSITORY,
                "source_kind": "github_read_only",
            },
        )
        extra_factory.run_stage(extra_run, "analyze")
        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Independent Operator",
                    policy_sha256=proposed["policy_sha256"],
                    repository=_REPOSITORY,
                )
            )
        proposal_file.unlink()
        proposed = evidence_learning._command_propose(
            self._cli_args(proposer="Training Operator")
        )
        self.assertEqual(proposed["status"], "proposed")

        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Training Operator",
                    policy_sha256=proposed["policy_sha256"],
                    repository=_REPOSITORY,
                )
            )
        self.assertFalse((self.policy_dir / "active.json").exists())

        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Independent Operator",
                    policy_sha256="0" * 64,
                    repository=_REPOSITORY,
                )
            )
        approved = evidence_learning._command_approve(
            self._cli_args(
                approver="Independent Operator",
                policy_sha256=proposed["policy_sha256"],
                repository=_REPOSITORY,
            )
        )
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(
            evidence_learning._command_status(argparse.Namespace(policy_dir=self.policy_dir))["status"],
            "enabled",
        )
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            ordinary_factory._review_once("analyze", ordinary_artifact, ordinary_state, ordinary_run)
        self.assertEqual(ordinary_agent.calls[-1], baseline_prompt)

        (self.repo.root / "revision-marker.txt").write_text("future approved run\n", encoding="utf-8")
        _git(self.repo.root, "add", "revision-marker.txt")
        _git(self.repo.root, "commit", "-m", "future matching input")
        repo = Repository(self.repo.root)
        agent = ScriptedAgent(
            "future-approved",
            target_path=_TARGET,
            expect_prefetch=True,
            followup_after_prefetch=_SUPPLEMENTAL,
        )
        factory = Factory(repo, agent)
        run_id = factory.new_run()
        factory.store.bind_issue(
            run_id,
            {
                "number": 333,
                "title": "Billing reconciliation calculation behavior h-large-omission.md",
                "body": "A similar future request.",
                "state": "OPEN",
                "url": f"https://github.com/{_REPOSITORY}/issues/333",
                "repository": _REPOSITORY,
                "source_kind": "github_read_only",
            },
        )
        state = factory.store.load(run_id)
        live_artifact = sources.analyze(repo, state["revision"])
        live_initial = workflow._source_context(repo, state["revision"], live_artifact, state["issue"])
        live_catalog = workflow._available_source_evidence(run_id, 1, live_artifact, live_initial)
        loaded_policy = evidence_learning._active_policy(self.policy_dir, repo.root)
        self.assertIsNotNone(loaded_policy)
        direct_prefetch = evidence_learning.prefetch_review_sources(
            repo,
            run_id,
            state["issue"],
            live_artifact,
            live_initial,
            live_catalog,
            policy_dir=self.policy_dir,
        )
        self.assertIsNotNone(
            direct_prefetch[1],
            "direct prefetch failed: "
            f"issue={state['issue']!r}, catalog={[item['path'] for item in live_catalog]!r}, "
            f"policy={loaded_policy[0]!r}, "
            f"initial={[ (item['path'], isinstance(item.get('content'), str)) for item in live_initial ]!r}",
        )
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(len(agent.calls), 2)
        live = agent.calls[0]["prerequisites"]
        self.assertEqual(live["prefetch_displaced_source_files"], direct_prefetch[2])
        self.assertTrue(live["prefetch_displaced_source_files"])
        self.assertTrue(
            all(
                item.get("content") is None
                and item.get("omission_reason")
                for item in live["prefetch_displaced_source_files"]
            )
        )
        self.assertNotIn(_TARGET, {item["path"] for item in live["available_source_evidence"]})
        final = factory.store.load(run_id)
        self.assertEqual(final["stages"]["analyze"]["status"], "passed")
        self.assertEqual(final["stages"]["analyze"]["attempts"], 1)
        review = final["reviews"]["analyze"]
        application_audit = review["learned_prefetch_audit"]
        self.assertEqual(application_audit["run_id"], run_id)
        self.assertEqual(application_audit["attempt"], 1)
        self.assertEqual(application_audit["pinned_revision"], state["revision"])
        self.assertEqual(application_audit["policy_sha256"], proposed["policy_sha256"])
        self.assertEqual(application_audit["original_evidence"]["path"], _TARGET)
        self.assertEqual(application_audit["current_evidence"], application_audit["original_evidence"])
        self.assertTrue(application_audit["omitted_metadata_evidence"])
        self.assertIn("evidence_retry", review)
        audit_marker = evidence_learning._PREFETCH_AUDIT_PREFIX + evidence_learning._canonical_json(application_audit)
        self.assertEqual(review["evidence"].count(audit_marker), 1)
        self.assertEqual(
            sum(item["items"].count(audit_marker) for item in final["evidence"] if item["stage"] == "analyze"),
            1,
        )
        self.assertEqual(evidence_learning._positive_observation(repo, run_id, final), None)
        self.assertEqual(evidence_learning._control_observation(repo, run_id, final), None)

        tampered = copy.deepcopy(final)
        bad_review = tampered["reviews"]["analyze"]
        bad_review["learned_prefetch_audit"]["pinned_revision"] = "0" * 40
        bad_marker = evidence_learning._PREFETCH_AUDIT_PREFIX + evidence_learning._canonical_json(
            bad_review["learned_prefetch_audit"]
        )
        bad_review["evidence"] = [item for item in bad_review["evidence"] if not item.startswith(evidence_learning._PREFETCH_AUDIT_PREFIX)]
        bad_review["evidence"].append(bad_marker)
        bad_digest = evidence_learning._state_digest(bad_review)
        tampered["stages"]["analyze"]["history"][-1]["review_sha256"] = bad_digest
        tampered["stages"]["analyze"]["review_sha256"] = bad_digest
        for record in tampered["evidence"]:
            if record["stage"] == "analyze":
                record["items"] = [item for item in record["items"] if not item.startswith(evidence_learning._PREFETCH_AUDIT_PREFIX)]
                record["items"].append(bad_marker)
        with self.assertRaises(StateError):
            factory.store._validate_state(tampered, run_id)

        (repo.root / "revision-marker.txt").write_text("future first pass\n", encoding="utf-8")
        _git(repo.root, "add", "revision-marker.txt")
        _git(repo.root, "commit", "-m", "future matching first pass")
        repo = Repository(repo.root)
        first_pass_agent = ScriptedAgent(
            "future-first-pass", target_path=_TARGET, expect_prefetch=True
        )
        first_pass_factory = Factory(repo, first_pass_agent)
        first_pass_run = first_pass_factory.new_run()
        first_pass_factory.store.bind_issue(
            first_pass_run,
            {
                "number": 336,
                "title": "Billing reconciliation calculation behavior h-large-omission.md",
                "body": "A separate matching request.",
                "state": "OPEN",
                "url": f"https://github.com/{_REPOSITORY}/issues/336",
                "repository": _REPOSITORY,
                "source_kind": "github_read_only",
            },
        )
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            first_pass_factory.run_stage(first_pass_run, "analyze")
        first_pass_state = first_pass_factory.store.load(first_pass_run)
        self.assertEqual(first_pass_state["reviews"]["analyze"]["verdict"], "PASS")
        self.assertNotIn("evidence_retry", first_pass_state["reviews"]["analyze"])
        self.assertEqual(
            first_pass_state["reviews"]["analyze"]["learned_prefetch_audit"]["run_id"],
            first_pass_run,
        )
        self.assertIsNone(
            evidence_learning._control_observation(repo, first_pass_run, first_pass_state)
        )

        disabled = evidence_learning._command_disable(
            self._cli_args(operator="Independent Operator", reason="operator declined rollout")
        )
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(
            evidence_learning._command_status(argparse.Namespace(policy_dir=self.policy_dir))["status"],
            "disabled",
        )
        self.assertFalse(proposal_file.exists())
        with self.assertRaises(ValueError):
            evidence_learning._command_approve(
                self._cli_args(
                    approver="Independent Operator",
                    policy_sha256=proposed["policy_sha256"],
                    repository=_REPOSITORY,
                )
            )
        history = evidence_learning._history(self.policy_dir)
        disable_events = [event for event in history["events"] if event["kind"] == "disabled"]
        self.assertEqual(len(disable_events), 1)
        self.assertEqual(disable_events[0]["reason"], "operator declined rollout")
        fresh_proposal = evidence_learning._command_propose(
            self._cli_args(proposer="Training Operator")
        )
        self.assertEqual(fresh_proposal["status"], "proposed")
        self.assertEqual(
            evidence_learning._command_status(argparse.Namespace(policy_dir=self.policy_dir))["status"],
            "disabled",
        )
        fresh_approval = evidence_learning._command_approve(
            self._cli_args(
                approver="Independent Operator",
                policy_sha256=fresh_proposal["policy_sha256"],
                repository=_REPOSITORY,
            )
        )
        self.assertEqual(fresh_approval["status"], "approved")
        self.assertEqual(
            evidence_learning._command_status(argparse.Namespace(policy_dir=self.policy_dir))["status"],
            "enabled",
        )
        self.assertTrue(any(event["kind"] == "disabled" for event in evidence_learning._history(self.policy_dir)["events"]))
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            ordinary_factory._review_once("analyze", ordinary_artifact, ordinary_state, ordinary_run)
        self.assertEqual(ordinary_agent.calls[-1], baseline_prompt)

    def test_invalid_declined_disabled_and_no_room_keep_original_payload(self):
        policy, _report = self._build_approved_policy()
        positives, _controls = evidence_learning._collect_observations(self.repo)
        observation = next(
            item for item in positives if item.input_sha256 in policy["holdout_input_sha256"]
        )
        original = observation.initial_sources
        _declined, audit, displaced = evidence_learning.prefetch_review_sources(
            self.repo,
            observation.run_id,
            observation.issue,
            observation.artifact,
            original,
            observation.catalog,
            policy_dir=self.policy_dir,
        )
        self.assertIsNone(audit)
        self.assertEqual(displaced, [])
        self.assertIs(_declined, original)

        self.policy_dir.mkdir(mode=0o700)
        evidence_learning._write_private_json(
            self.policy_dir,
            "active.json",
            {
                "schema_version": 1,
                "enabled": True,
                "policy": policy,
                "policy_sha256": "f" * 64,
                "proposed_by": "A",
                "approved_by": "B",
                "approval": {"approved_by": "B", "policy_sha256": "f" * 64},
            },
        )
        with patch.object(evidence_learning, "DEFAULT_POLICY_DIR", self.policy_dir):
            unchanged, audit, displaced = evidence_learning.prefetch_review_sources(
                self.repo,
                observation.run_id,
                observation.issue,
                observation.artifact,
                original,
                observation.catalog,
            )
        self.assertIsNone(audit)
        self.assertEqual(displaced, [])
        self.assertEqual(unchanged, original)

        saturated_repo = _make_repo(
            self.root / "saturated-repo",
            {
                **{
                    f"{chr(ord('a') + index)}-small-{index}.md": "ordinary pinned source\n"
                    + "s" * 100
                    for index in range(workflow.MAX_CONTEXT_FILES)
                },
                _TARGET: "ordinary reference source\n" + "z" * 100,
            },
        )
        _git(saturated_repo.root, "remote", "add", "origin", "https://github.com/example/project.git")
        saturated_repo = Repository(saturated_repo.root)
        saturated_artifact = _analysis_artifact(saturated_repo)
        saturated = workflow._source_context(
            saturated_repo,
            saturated_repo.revision,
            saturated_artifact,
            observation.issue,
        )
        self.assertEqual(
            sum(isinstance(item.get("content"), str) for item in saturated),
            workflow.MAX_CONTEXT_FILES,
        )
        saturated_catalog = workflow._available_source_evidence(
            observation.run_id, 1, saturated_artifact, saturated
        )
        self.assertIn(_TARGET, {item["path"] for item in saturated_catalog})
        updated, audit, displaced = evidence_learning._prefetch_context(
            saturated_repo,
            observation.run_id,
            observation.issue,
            saturated_artifact,
            saturated,
            saturated_catalog,
            policy,
            evidence_learning._digest(policy),
        )
        self.assertIsNone(audit)
        self.assertEqual(displaced, [])
        self.assertEqual(updated, saturated)


if __name__ == "__main__":
    unittest.main()
