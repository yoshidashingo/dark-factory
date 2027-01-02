import copy
import functools
import hashlib
import json
import io
import contextlib
import os
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import agents as agent_module
from factory import cli, delivery, improvements, issue_intake, knowledge, preview, workflow
from factory import self_host
from factory import runtime_profile
from factory.agents import AgentError, AgentResponseContractError, AgentTimeoutError, AgentWireResponseContractError, CodexAgents
from factory import state as state_module
from factory.sources import Repository
from factory.state import STAGES, StateError
from factory.workflow import Factory, WorkflowError
from test_branch import isolate_git_environment


_IMAGE_ID = "sha256:" + "a" * 64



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

def recipe(*, include_red_team=True):
    checks = [
        {
            "id": "html-structure",
            "category": "static",
            "description": "Check the exported HTML structure.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
        {
            "id": "review-heading",
            "category": "acceptance",
            "description": "Check the approved heading change.",
            "argv": ["python3", "-I", "-c", "pass"],
            "regression_paths": ["index.html"],
        },
    ]
    if include_red_team:
        checks.append(
            {
                "id": "missing-page",
                "category": "red_team",
                "description": "Check that missing pages stay unavailable.",
                "argv": ["python3", "-I", "-c", "pass"],
            }
        )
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
        "health_path": "/",
        "checks": checks,
    }


def analysis_artifact(revision, *, paths=None, omitted=0):
    paths = paths or [f"src/module_{index:02}.py" for index in range(34)]
    files = []
    for index, path in enumerate(paths):
        excerpt = f"source {index}"
        files.append(
            {
                "path": path,
                "blob": f"{index + 1:040x}",
                "size": len(excerpt),
                "excerpt": excerpt,
                "excerpt_truncated": False,
                "excerpt_lines": 1,
            }
        )
    tracked = len(files) + omitted
    return {
        "revision": revision,
        "files": files,
        "summary": {
            "tracked_entries": tracked,
            "included_files": len(files),
            "omitted_files": omitted,
            "omissions": {"non_regular_file": omitted} if omitted else {},
            "omission_details": [],
            "omission_details_truncated": omitted,
            "scanned_blob_bytes": sum(item["size"] for item in files),
            "included_text_bytes": sum(item["size"] for item in files),
            "truncated_excerpts": 0,
            "caps": {
                "source_files": workflow.sources.MAX_SOURCE_FILES,
                "blob_bytes": workflow.sources.MAX_BLOB_BYTES,
                "total_bytes": workflow.sources.MAX_TOTAL_BYTES,
                "excerpt_chars": workflow.sources.MAX_EXCERPT_CHARS,
            },
        },
        "path_validation": {
            "revision": revision,
            "path_count": tracked,
            "valid": True,
            "violations": [],
            "collisions": [],
        },
        "producer": {"kind": "deterministic_source", "operation": "analyze"},
    }


def stops_at_a_block(test):
    """Run a test that drives one attempt per call, as with ``--no-auto-repair``."""
    original = Factory.run_stage

    def one_attempt(factory, run_id, stage, **kwargs):
        kwargs.setdefault("auto_repair", False)
        return original(factory, run_id, stage, **kwargs)

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        with patch.object(Factory, "run_stage", one_attempt):
            return test(*args, **kwargs)

    return wrapper


class FixtureAgents:
    def __init__(self, *, block_once=None):
        self.calls = []
        self.block_once = set(block_once or ())
        self.blocked = set()
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        source_path = getattr(self, "scoped_source_path", "index.html")
        self.sequence += 1
        session = f"fixture-session-{self.sequence}"
        self.calls.append(
            {
                "stage": stage,
                "role": role,
                "instructions": instructions,
                "data": data,
                "schema": schema,
                "session_id": session,
            }
        )
        metadata = {
            "session_id": session,
            "requested_model": "codex-default",
            "requested_effort": "max",
        }
        if stage == "issue_triage":
            if role == "worker":
                return (
                    {
                        "decision": "adopt",
                        "rationale": "The fixture issue describes a bounded heading change.",
                        "reasons": ["fixture acceptance details are actionable"],
                        "dependencies": [],
                        "estimate_minutes": 30,
                        "reconsideration": "Revisit if the issue snapshot changes.",
                    },
                    metadata,
                )
            return (
                {
                    "verdict": "PASS",
                    "decision": "adopt",
                    "rationale": "Independently checked the fixture issue and worker decision.",
                },
                metadata,
            )
        if role == "reviewer":
            if stage in self.block_once and stage not in self.blocked:
                self.blocked.add(stage)
                response = {
                    "verdict": "BLOCK",
                    "evidence": ["The requirement artifact needs revision."],
                    "reason_code": "requirement_mismatch",
                    "feedback_ids": ["REQ-001"],
                }
                if "repair_findings" in schema.get("properties", {}):
                    response["repair_findings"] = []
                if "prior_block_resolution" in schema.get("properties", {}):
                    response["prior_block_resolution"] = _prior_block_resolution(data, "BLOCK")
                return (
                    response,
                    metadata,
                )
            response = {
                "verdict": "PASS",
                "evidence": ["The pinned artifact and its evidence IDs were checked."],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            if "prior_block_resolution" in schema.get("properties", {}):
                response["prior_block_resolution"] = _prior_block_resolution(data, "PASS")
            return (
                response,
                metadata,
            )
        if stage == "requirements":
            return (
                {
                    "summary": "Update the visible checkout heading.",
                    "requirements": [
                        {
                            "id": "REQ-001",
                            "text": "Change the checkout page heading.",
                            "source": "issue",
                            "evidence_paths": [source_path],
                        }
                    ],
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
                    "summary": "The heading text changes on the checkout page.",
                    "criteria": [
                        {
                            "id": "AC-001",
                            "requirement_id": "REQ-001",
                            "given": "The checkout page is loaded.",
                            "when": "The page is rendered.",
                            "then": "The approved checkout heading is visible.",
                            "check_ids": ["review-heading"],
                        }
                    ],
                    "lean": {
                        "decision": "not_applicable",
                        "property": "No nontrivial state invariant is introduced.",
                        "rationale": "This scoped change replaces static page text.",
                        "scope": f"The visible text in {source_path}.",
                    },
                },
                metadata,
            )
        if stage == "implement":
            return (
                {
                    "summary": "Update the checkout page heading.",
                    "edits": [{"path": source_path, "content": "<h1>Checkout review</h1>\n"}],
                },
                metadata,
            )
        raise AssertionError(f"Unexpected worker stage: {stage}")


class ManyRequirementAgents(FixtureAgents):
    """Return a synthetic requirement set and criteria set of a chosen size."""

    def __init__(self, requirements=24, criteria=40, *, block_once=None):
        super().__init__(block_once=block_once)
        self.requirement_count = requirements
        self.criteria_count = criteria

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if role == "worker" and stage in {"requirements", "spec"}:
            # A blocked candidate cannot be submitted again unchanged.
            response["summary"] += f" Candidate {metadata['session_id']}."
        if role == "worker" and stage == "requirements":
            base = response["requirements"][0]
            response["requirements"] = [
                {**base, "id": f"REQ-{index:03d}", "text": f"Synthetic numbered item {index}."}
                for index in range(1, self.requirement_count + 1)
            ]
        if role == "worker" and stage == "spec":
            base = response["criteria"][0]
            response["criteria"] = [
                {
                    **base,
                    "id": f"AC-{index:03d}",
                    "requirement_id": f"REQ-{(index - 1) % self.requirement_count + 1:03d}",
                }
                for index in range(1, self.criteria_count + 1)
            ]
        return response, metadata


class QuotingReviewAgents(FixtureAgents):
    """Block the first requirements candidate with chosen quotes and reason."""

    def __init__(self, quotes=(), reason="requirement_mismatch"):
        super().__init__(block_once={"requirements"})
        self.quotes, self.reason = quotes, reason

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage == "requirements" and role == "worker":
            response["requirements"][0]["text"] = (
                "Synthetic candidate sentence that only the blocked attempt ever held."
            )
        if stage == "requirements" and role == "reviewer" and response.get("verdict") == "BLOCK":
            response["reason_code"] = self.reason
            response["repair_findings"] = [
                {
                    "requirement_id": None,
                    "evidence_id": None,
                    "gap_kind": "missing_behavior",
                    "issue_quote": quote,
                    "explanation": f"Synthetic gap {index}.",
                }
                for index, quote in enumerate(self.quotes, start=1)
            ]
        return response, metadata


class ManyFeedbackAgents(ManyRequirementAgents):
    """A requirements reviewer that names more candidate IDs than a review keeps."""

    def __init__(self, verdict="BLOCK", named=12):
        super().__init__(12, 12, block_once={"requirements"} if verdict == "BLOCK" else None)
        self.verdict, self.named = verdict, named

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage == "requirements" and role == "reviewer" and response["verdict"] == self.verdict:
            response["feedback_ids"] = [f"REQ-{index:03d}" for index in range(1, self.named + 1)]
            if self.verdict == "BLOCK":
                response["repair_findings"] = [
                    {
                        "requirement_id": requirement_id,
                        "evidence_id": None,
                        "gap_kind": "incorrect_behavior",
                        "issue_quote": None,
                        "explanation": f"Synthetic gap at {requirement_id}.",
                    }
                    for requirement_id in ("REQ-001", "REQ-011", "REQ-012")
                ]
        return response, metadata


class GraphReviewSequenceAgents(FixtureAgents):
    """Use fixed synthetic graph reviewer outputs while retaining local call logs."""

    def __init__(self, graph_reviews):
        super().__init__()
        self.graph_reviews = list(graph_reviews)

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage != "graph" or role != "reviewer":
            return response, metadata
        if not self.graph_reviews:
            raise AssertionError("Unexpected graph reviewer call")
        queued = self.graph_reviews.pop(0)
        if isinstance(queued, BaseException):
            raise queued
        if isinstance(queued, tuple):
            queued, session_id = queued
            metadata["session_id"] = session_id
            self.calls[-1]["session_id"] = session_id
        return copy.deepcopy(queued), metadata


class RequirementRepairAgents(FixtureAgents):
    """Produce two synthetic requirements BLOCKs over one adopted issue."""

    candidate_texts = (
        "Synthetic requirement candidate wording, attempt one.",
        "Revised synthetic requirement wording, attempt two.",
    )
    reviewer_texts = (
        "RAW_REQUIREMENTS_REVIEW_ATTEMPT_ONE",
        "RAW_REQUIREMENTS_REVIEW_ATTEMPT_TWO",
    )

    def __init__(self):
        super().__init__()
        self.requirement_worker_calls = []
        self.finding_requirement_id = "REQ-001"
        self.finding_evidence_id = None

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage == "requirements" and role == "worker":
            attempt = len(self.requirement_worker_calls)
            self.requirement_worker_calls.append(copy.deepcopy(data))
            response["requirements"][0]["text"] = self.candidate_texts[attempt]
            return response, metadata
        if stage == "requirements" and role == "reviewer":
            catalog = data["prerequisites"].get("requirement_evidence")
            if not isinstance(catalog, list) or not catalog:
                raise AssertionError("requirements reviewer needs the host-issued evidence catalog")
            evidence_id = next(
                item["id"] for item in catalog if item.get("source") == "issue_body"
            )
            if self.finding_evidence_id is not None:
                evidence_id = self.finding_evidence_id
            attempt = len(self.requirement_worker_calls) - 1
            review = {
                "verdict": "BLOCK",
                "evidence": [self.reviewer_texts[attempt]],
                "reason_code": "requirement_mismatch",
                "feedback_ids": ["REQ-001"],
                "repair_findings": [
                    {
                        "requirement_id": self.finding_requirement_id,
                        "evidence_id": evidence_id,
                        "gap_kind": "missing_behavior",
                        "issue_quote": None,
                        "explanation": None,
                    }
                ],
            }
            if "prior_block_resolution" in schema.get("properties", {}):
                review["prior_block_resolution"] = _prior_block_resolution(data, "BLOCK")
            return review, metadata
        return response, metadata


_SCOPE_LINE = "Read only index.html while you work."


class UnverifiedStatementAgents(FixtureAgents):
    """Keep chosen synthetic passages out of the requirements."""

    def __init__(self, statements=(("reading_scope", _SCOPE_LINE),), approve=True):
        super().__init__()
        self.statements, self.approve = statements, approve

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage == "requirements" and role == "worker":
            response["unverified_statements"] = [
                {"kind": kind, "issue_quote": quote} for kind, quote in self.statements
            ]
        if role == "reviewer" and "approved_unverified_statement_ids" in schema.get("properties", {}):
            response["approved_unverified_statement_ids"] = (
                [f"UNV-{index:03d}" for index in range(1, len(self.statements) + 1)] if self.approve else []
            )
        return response, metadata


def _advisory(stage):
    return {"text": f"ADVISORY_CANARY_206 the {stage} candidate uses an unclear name", "reason": "A preference, not a requirement."}


class AdvisoryAgents(FixtureAgents):
    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if "advisories" in schema.get("properties", {}):
            response = {**response, "advisories": [_advisory(stage)]}
        return response, metadata


class _DeadThread:
    @staticmethod
    def is_alive():
        return False


class FakeDeployment:
    checks_pass = True
    instances = []

    def __init__(self, snapshot, recipe_value, *, run_id=None, ttl_seconds=None):
        self.snapshot = Path(snapshot)
        self.recipe = recipe_value
        self.run_id = run_id
        self.ttl_seconds = ttl_seconds
        self.health = {
            "status": "healthy",
            "image": recipe_value["image"],
            "image_id": _IMAGE_ID,
            "docker_context": "default",
            "http_status": 200,
        }
        self._proxy_thread = _DeadThread()
        self.proxy_stopped = False
        self.cleanup_status = {"status": "removed"}
        self.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        return False

    def start_proxy(self, _port=0):
        return "http://127.0.0.1:41999/"

    def stop_proxy(self):
        self.proxy_stopped = True

    def run_checks(self):
        return self._run_checks(self.recipe["checks"])

    def run_regression_checks(self, check_ids):
        by_id = {item["id"]: item for item in self.recipe["checks"]}
        return self._run_checks([by_id[identifier] for identifier in check_ids])

    def _run_checks(self, checks):
        return [
            {
                "id": item["id"],
                "category": item["category"],
                "description": item["description"],
                "argv": list(item["argv"]),
                "exit_code": 0 if self.checks_pass else 1,
                "timed_out": False,
                "duration_seconds": 0.01,
                "passed": self.checks_pass,
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
            }
            for item in checks
        ]


FIFTEEN_ITEMS = "\n".join(
    f"{number}. Synthetic toolbar rule number {number} applies." for number in range(1, 16)
)


class MissingItemAgents(FixtureAgents):
    """Block two 12-row candidates made from an issue with 15 numbered items."""

    candidates = (range(1, 13), [*range(1, 11), 13, 14])
    reviews = (
        # (quoted passage, requirement_id, gap_kind)
        [
            ("13. Synthetic toolbar rule number 13 applies.", None, "missing_behavior"),
            ("14. Synthetic toolbar rule\n number 14 applies.", None, "missing_behavior"),
            ("15. Synthetic toolbar rule number 15 applies.", None, "missing_behavior"),
            ("A passage that the issue does not contain.", "REQ-001", "incorrect_behavior"),
        ],
        [
            ("11. Synthetic toolbar rule number 11 applies.", None, "missing_behavior"),
            ("15. Synthetic toolbar rule number 15 applies.", None, "missing_behavior"),
        ],
    )

    def __init__(self):
        super().__init__()
        self.requirement_worker_calls = []

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage != "requirements":
            return response, metadata
        if role == "worker":
            self.requirement_worker_calls.append(copy.deepcopy(data))
            row = response["requirements"][0]
            response["requirements"] = [
                {**row, "id": f"REQ-{index:03d}", "text": f"Candidate row for rule {number}."}
                for index, number in enumerate(
                    self.candidates[len(self.requirement_worker_calls) - 1], start=1
                )
            ]
            return response, metadata
        attempt = len(self.requirement_worker_calls)
        evidence_id = next(
            item["id"]
            for item in data["prerequisites"]["requirement_evidence"]
            if item["source"] == "issue_body"
        )
        review = {
            "verdict": "BLOCK",
            "evidence": [f"SYNTHETIC_REASON_{attempt}: numbered rules are absent."],
            "reason_code": "requirement_mismatch",
            "feedback_ids": ["REQ-001"],
            "repair_findings": [
                {
                    "requirement_id": requirement_id,
                    "evidence_id": evidence_id,
                    "gap_kind": gap_kind,
                    "issue_quote": quote,
                    "explanation": f"SYNTHETIC_EXPLANATION_{attempt}: not covered.",
                }
                for quote, requirement_id, gap_kind in self.reviews[attempt - 1]
            ],
        }
        if "prior_block_resolution" in schema.get("properties", {}):
            review["prior_block_resolution"] = _prior_block_resolution(data, "BLOCK")
        return review, metadata


def skips_premise_check(test):
    """Keep the extra premise request (#144) away from fakes that count or queue worker calls."""
    if not getattr(test, "asks_premise", False):
        patcher = patch.object(
            workflow.Factory, "_ask_premise", return_value={"statement": None, "verified": False})
        patcher.start()
        test.addCleanup(patcher.stop)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        skips_premise_check(self)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        template = isolate_git_environment(self, self.root)
        FakeDeployment.instances = []
        FakeDeployment.checks_pass = True
        self.preview_patch = patch("factory.workflow.preview.deployment", FakeDeployment)
        self.preview_patch.start()
        self.addCleanup(self.preview_patch.stop)
        self.snapshot_root_patch = patch(
            "factory.workflow._default_snapshot_root",
            return_value=self.root / "persistent-snapshots",
        )
        self.snapshot_root_patch.start()
        self.addCleanup(self.snapshot_root_patch.stop)
        self.auth_patch = patch(
            "factory.runtime_auth.default_key_path",
            return_value=self.root / "operator-config" / "runtime-auth.key",
        )
        self.auth_patch.start()
        self.addCleanup(self.auth_patch.stop)
        self.residue_patch = patch(
            "factory.workflow.preview.run_residue",
            return_value={"status": "absent", "active": 0, "expired": 0},
        )
        self.residue_patch.start()
        self.addCleanup(self.residue_patch.stop)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "--local", "core.hooksPath", str(template))
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        (self.repo_root / "index.html").write_text("<h1>Checkout</h1>\n", encoding="utf-8")
        (self.repo_root / "README.md").write_text(
            "A checkout page fixture for the workflow.\n", encoding="utf-8"
        )
        self.git("add", "index.html", "README.md")
        self.git("commit", "-m", "initial fixture")
        self.repo = Repository(self.repo_root)
        self.fixture = self.root / "issue.json"
        self.write_issue()
        self.agent = FixtureAgents()
        self.factory = Factory(self.repo, self.agent, recipe())

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "strict").strip()

    def write_issue(self, *, body="Please change the heading shown on the checkout page."):
        self.fixture.write_text(
            json.dumps(
                {
                    "number": 7,
                    "title": "Update the checkout heading",
                    "body": body,
                    "state": "OPEN",
                    "url": "https://github.com/example/project/issues/7",
                    "repository": "example/project",
                }
            ),
            encoding="utf-8",
        )

    def scoped_factory(self, *, paths=("README.md",)):
        scoped_recipe = recipe()
        scoped_recipe["image"] = _IMAGE_ID
        self.agent.scoped_source_path = paths[0]
        issue = workflow.sources.read_issue(
            self.repo, "example/project#7", self.fixture
        )
        grant_payload = {
            "schema_version": 1,
            "repo_root": str(self.repo.root),
            "git_common_dir": str(self.repo.common_dir),
            "base_revision": self.repo.revision,
            "issue": "example/project#7",
            "issue_sha256": self_host.issue_digest(issue, self.repo.revision),
            "paths": list(paths),
            "runner_sha256": self_host.runner_sha256(),
            "recipe_sha256": self_host.recipe_digest(scoped_recipe),
            "image_id": _IMAGE_ID,
        }
        grant_path = self.root.resolve() / f"grant-{len(paths)}.json"
        grant_path.write_text(json.dumps(grant_payload), encoding="utf-8")
        grant_path.chmod(0o600)
        grant = self_host.load_grant(grant_path, self.repo)
        return Factory(self.repo, self.agent, scoped_recipe, self_host=grant), grant

    def run_before_issue(self, run_id):
        self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "graph")

    def _synthetic_graph_run(self, graph_reviews):
        agents = GraphReviewSequenceAgents(graph_reviews)
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        return factory, agents, run_id

    def _interrupt_review(self, stage, interrupt):
        """Stop the next review of ``stage`` and return the run, its history and a retry function."""
        run_id = self.factory.new_run()
        if stage != "analyze":
            self.run_before_issue(run_id)
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.factory.triage_issue_intake(run_id)
        respond = self.agent.respond

        def stopped(asked, role, *request):
            answer = respond(asked, role, *request)
            if (asked, role) == (stage, "reviewer"):
                raise interrupt
            return answer

        self.agent.respond = stopped
        # A failure of the review ends the stage with an error of the store.
        with self.assertRaises(type(interrupt) if not isinstance(interrupt, Exception) else StateError):
            self.factory.run_stage(run_id, stage)
        self.agent.respond = respond
        return run_id

    def _review_data(self, stage):
        return [call["data"] for call in self.agent.calls if (call["stage"], call["role"]) == (stage, "reviewer")]

    def _unverified_run(self, agents, *lines):
        self.write_issue(body="\n".join(["Please change the checkout heading.", *lines]))
        factory, run_id = self._requirements_ready(agents)
        return factory, run_id

    def _requests(self, agents, stage, role):
        return [call for call in agents.calls if (call["stage"], call["role"]) == (stage, role)]

    def test_issue226_unverified_statement_is_listed_apart_and_not_blockable_downstream(self):
        agents = UnverifiedStatementAgents()
        factory, run_id = self._unverified_run(agents, _SCOPE_LINE)
        artifact = factory.run_stage(run_id, "requirements")
        self.assertEqual([item["id"] for item in artifact["requirements"]], ["REQ-001"])
        self.assertEqual(
            [(item["id"], item["kind"], item["location"]["line_start"]) for item in artifact["unverified_statements"]],
            [("UNV-001", "reading_scope", 2)],
        )
        factory.run_stage(run_id, "spec")
        factory.run_stage(run_id, "implement")
        [worker] = self._requests(agents, "spec", "worker")
        self.assertIn("Write no criterion for them", worker["instructions"])
        self.assertEqual(worker["data"]["requirements"]["unverified_statements"][0]["issue_quote"], _SCOPE_LINE)
        for stage in ("spec", "implement"):
            [review] = self._requests(agents, stage, "reviewer")
            listed = review["data"]["prerequisites"]["approved_requirements"]["unverified_statements"]
            self.assertEqual([item["issue_quote"] for item in listed], [_SCOPE_LINE])
            self.assertIn("Do not BLOCK because a listed passage", review["instructions"])
        status = self._safe_status(factory, run_id)
        self.assertEqual(
            status["unverified_statements"],
            [{"id": "UNV-001", "kind": "reading_scope", "status": "unverified",
              "source": "issue_body", "line_start": 2, "line_end": 2}],
        )
        self.assertNotIn(_SCOPE_LINE, json.dumps(status))

    def test_issue226_without_statements_downstream_requests_are_unchanged(self):
        factory, run_id = self._requirements_ready(self.agent)
        artifact = factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "spec")
        self.assertNotIn("unverified_statements", artifact)
        self.assertNotIn("unverified_statements", factory.status(run_id))
        for call in self.agent.calls:
            if call["stage"] == "spec":
                self.assertNotIn("unverified_statement", call["instructions"])
            if call["stage"] == "spec" or (call["stage"], call["role"]) == ("requirements", "reviewer"):
                self.assertNotIn("unverified_statement", json.dumps([call["data"], call["schema"]]))

    def test_issue226_statement_must_quote_the_issue_and_be_approved(self):
        for agents, lines in (
            (UnverifiedStatementAgents((("work_procedure", "Words the issue never says."),)), ()),
            (UnverifiedStatementAgents(approve=False), (_SCOPE_LINE,)),
        ):
            with self.subTest(lines=lines):
                factory, run_id = self._unverified_run(agents, *lines)
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "requirements", auto_repair=False)
                record = factory.store.load(run_id)["stages"]["requirements"]
                self.assertEqual(
                    (record["status"], record["history"][-1]["failure_class"]),
                    ("failed", "response_contract"),
                )

    def test_issue226_start_point_in_the_base_is_verified_with_its_distance(self):
        old = self.git_text("rev-parse", "HEAD")
        (self.repo_root / "README.md").write_text("A second synthetic commit.\n", encoding="utf-8")
        self.git("commit", "-am", "second fixture")
        self.repo = Repository(self.repo_root)
        line = f"Start from commit {old[:10]}."
        factory, run_id = self._unverified_run(UnverifiedStatementAgents((("start_point", line),)), line)
        artifact = factory.run_stage(run_id, "requirements")
        self.assertEqual(
            artifact["unverified_statements"][0]["commits"], [{"commit": old, "commits_between": 1}]
        )
        [row] = self._safe_status(factory, run_id)["unverified_statements"]
        self.assertEqual((row["status"], row["commits"][0]["commit"]), ("verified", old))

    def test_issue226_start_point_outside_the_base_stops_at_requirements(self):
        tree = self.git_text("rev-parse", "HEAD^{tree}")
        side = self.git_text("commit-tree", tree, "-m", "synthetic side commit")
        for line in (f"Start from commit {side}.", "Start from commit 0000000000.", "Start from the old release."):
            with self.subTest(line=line):
                agents = UnverifiedStatementAgents((("start_point", line),))
                factory, run_id = self._unverified_run(agents, line)
                with self.assertRaisesRegex(StateError, "start point named in the issue"):
                    factory.run_stage(run_id, "requirements")
                record = factory.store.load(run_id)["stages"]["requirements"]
                self.assertEqual(record["history"][-1]["failure_class"], "start_point_mismatch")
                self.assertEqual(self._requests(agents, "requirements", "reviewer"), [])
                gate = self._safe_status(factory, run_id)["stop_gate"]
                self.assertEqual(gate["guidance_code"], "start_point_mismatch")

    def _start_point(self, line):
        agents = UnverifiedStatementAgents((("start_point", line),))
        factory, run_id = self._unverified_run(agents, line)
        return factory, run_id

    def test_issue226_dates_and_numbers_beside_a_start_commit_are_not_commits(self):
        head = self.git_text("rev-parse", "HEAD")
        for line in (
            f"Start from commit {head[:10]} (baseline dated 20270115).",
            f"Start from {head[:10]}, measured 2027-01-15 with 12345678 rows, and added tests.",
            f"Start from commit {head[:10]} and 20270115 is the baseline date.",
            f"Start from commit {head[:4]}.",
            f"基点はコミット {head[:4]} です。",
            f"Start from {head}.",
        ):
            with self.subTest(line=line):
                factory, run_id = self._start_point(line)
                [statement] = factory.run_stage(run_id, "requirements")["unverified_statements"]
                self.assertEqual(statement["commits"], [{"commit": head, "commits_between": 0}])

    def test_issue226_every_unresolved_commit_reference_stops_the_run(self):
        head = self.git_text("rev-parse", "HEAD")[:10]
        for line in (
            f"Start from commits {head} and deadbeef.",
            f"Start from {head} and deadbeef.",
            "Start from commit deadbeef.",
            "Start from commit 2027.",
            f"Start from commits {head}, 1234567.",
            f"Start from {head} or abc1234.",
        ):
            with self.subTest(line=line):
                factory, run_id = self._start_point(line)
                with self.assertRaisesRegex(StateError, "start point named in the issue"):
                    factory.run_stage(run_id, "requirements")

    def test_issue226_joined_commit_ids_are_all_checked(self):
        head = self.git_text("rev-parse", "HEAD")[:10]
        tree = self.git_text("rev-parse", "HEAD^{tree}")
        side = self.git_text("commit-tree", tree, "-m", "synthetic side commit")[:10]
        lines = [
            f"Start from commits {first}{mark}{second}."
            for mark in ("/", "-", ":", ".", "..", "...")
            for first, second in ((head, side), (side, head))
        ]
        lines += [
            f"Start from commits {head}-deadbeef.",
            f"Start from commits {head}:beef.",
            f"Start from commits {head}/1234567.",
        ]
        for line in lines:
            with self.subTest(line=line):
                factory, run_id = self._start_point(line)
                with self.assertRaisesRegex(StateError, "start point named in the issue"):
                    factory.run_stage(run_id, "requirements")

    def test_issue226_dates_versions_and_words_beside_joined_text_are_not_commits(self):
        head = self.git_text("rev-parse", "HEAD")[:10]
        for line in (
            f"Start from commit {head} as of 2027-01-15, 2027/01/15, 15.01.2027 or 12:3456.",
            f"Start from commits {head} and added tests.",
        ):
            with self.subTest(line=line):
                factory, run_id = self._start_point(line)
                [statement] = factory.run_stage(run_id, "requirements")["unverified_statements"]
                self.assertEqual(len(statement["commits"]), 1)

    def test_issue226_a_finding_on_a_listed_statement_keeps_the_other_findings(self):
        class Finding(UnverifiedStatementAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "requirements" and role == "reviewer":
                    response.update(
                        verdict="BLOCK", reason_code="requirement_mismatch",
                        feedback_ids=["REQ-001", "UNV-001"], approved_unverified_statement_ids=[],
                        repair_findings=[
                            {"requirement_id": identifier, "evidence_id": None, "gap_kind": kind,
                             "issue_quote": None, "explanation": None}
                            for identifier, kind in (
                                ("REQ-001", "incorrect_behavior"), ("UNV-001", "missing_behavior"),
                            )
                        ],
                    )
                return response, metadata

        factory, run_id = self._unverified_run(Finding(), _SCOPE_LINE)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        entry = factory.store.load(run_id)["stages"]["requirements"]["history"][-1]
        findings = factory.store.requirement_repair_context(run_id, entry)["findings"]
        self.assertEqual(
            sorted((item["requirement_id"] or "", item["gap_kind"]) for item in findings),
            [("", "missing_behavior"), ("REQ-001", "incorrect_behavior")],
        )

    def test_issue226_a_git_failure_is_not_a_start_point_mismatch(self):
        line = f"Start from commit {self.git_text('rev-parse', 'HEAD')}."
        real = workflow.sources.git_run
        for command in ("rev-parse", "merge-base", "rev-list"):
            with self.subTest(command=command):
                factory, run_id = self._start_point(line)

                def broken(root, *args, **kwargs):
                    if args[:2] == ("--no-replace-objects", command):
                        return subprocess.CompletedProcess(args, 128, b"", b"fatal: synthetic")
                    return real(root, *args, **kwargs)

                with patch("factory.workflow.sources.git_run", broken):
                    with self.assertRaisesRegex(StateError, "Git could not check the start point"):
                        factory.run_stage(run_id, "requirements")
                history = factory.store.load(run_id)["stages"]["requirements"]["history"]
                self.assertEqual(history[-1]["failure_class"], "unknown")

    def test_issue226_blocked_unverified_statement_reaches_the_retry(self):
        class Rejecting(UnverifiedStatementAgents):
            reviews = 0

            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "requirements" and role == "worker":
                    response["summary"] += f" Candidate {metadata['session_id']}."
                if stage == "requirements" and role == "reviewer":
                    self.reviews += 1
                    if self.reviews == 1:
                        response.update(
                            verdict="BLOCK", reason_code="requirement_mismatch",
                            feedback_ids=["UNV-001"], approved_unverified_statement_ids=[],
                        )
                    elif "prior_block_resolution" in response:
                        response["prior_block_resolution"] = _prior_block_resolution(data, "PASS")
                return response, metadata

        agents = Rejecting()
        factory, run_id = self._unverified_run(agents, _SCOPE_LINE)
        factory.run_stage(run_id, "requirements")
        _first, second = self._requests(agents, "requirements", "worker")
        self.assertEqual(second["data"]["prior_attempt_feedback"]["feedback_ids"], ["UNV-001"])
        note = second["data"]["previous_review"]["reviewer_notes"][0]
        for part in ("UNV-001", "reading_scope", "not approved", _SCOPE_LINE):
            self.assertIn(part, note)
        review = self._requests(agents, "requirements", "reviewer")[-1]
        self.assertEqual(review["data"]["prior_block_obligation"]["feedback_ids"], ["UNV-001"])

    def test_issue226_requirements_reviewer_is_told_to_block_an_unverifiable_requirement(self):
        factory, run_id = self._requirements_ready(self.agent)
        factory.run_stage(run_id, "requirements")
        [review] = self._requests(self.agent, "requirements", "reviewer")
        for part in (
            "BLOCK with requirement_mismatch a candidate requirement that only says which files",
            "how the author goes about the work",
            "which commit to start from",
            "stays a requirement even when no configured check can run it",
            "BLOCK with requirement_mismatch a candidate requirement that only lists what is not built",
        ):
            self.assertIn(part, review["instructions"])

    def test_issue260_scope_exclusion_is_listed_apart_and_checked_against_the_change(self):
        line = "- Out of scope: HTTP API, database"
        agents = UnverifiedStatementAgents((("scope_exclusion", "HTTP API, database"),))
        # The first occurrence is not marked; the recorded place is the marked one.
        factory, run_id = self._unverified_run(agents, "The HTTP API, database stay as they are.", line)
        artifact = factory.run_stage(run_id, "requirements")
        self.assertEqual([item["id"] for item in artifact["requirements"]], ["REQ-001"])
        [statement] = artifact["unverified_statements"]
        self.assertEqual((statement["kind"], statement["location"]["line_start"]), ("scope_exclusion", 3))
        factory.run_stage(run_id, "spec")
        factory.run_stage(run_id, "implement")
        [review] = self._requests(agents, "requirements", "reviewer")
        self.assertIn("Approve a scope_exclusion only when", review["instructions"])
        [worker] = self._requests(agents, "spec", "worker")
        self.assertIn("Write no criterion for them", worker["instructions"])
        [worker] = self._requests(agents, "implement", "worker")
        self.assertEqual(worker["data"]["requirements"]["scope_exclusions"], ["HTTP API, database"])
        self.assertIn("do not build or change anything that it excludes", worker["instructions"])
        block = "BLOCK with requirement_mismatch when the candidate builds or changes something"
        for stage in ("spec", "implement"):
            [review] = self._requests(agents, stage, "reviewer")
            self.assertEqual(block in review["instructions"], stage == "implement")
        [row] = self._safe_status(factory, run_id)["unverified_statements"]
        self.assertEqual((row["kind"], row["status"]), ("scope_exclusion", "unverified"))

    def test_issue260_scope_exclusion_must_be_marked_as_out_of_scope_by_the_issue(self):
        quote = "No database."
        for lines, marked in (
            (("## 対象外", "", "- No database."), True),
            (("## Out of scope:", "```", "code", "```", "No database."), True),
            (("## Out of scope:", "```", "## Notes", "```", "No database."), False),
            (("## 対象外", "- 画面", "", "受け入れ条件", "---", "- No database."), False),
            (("## 対象外", "- 画面", "", "No database.", "==="), False),
            (("## 対象外", "- 画面 <!--", "## Rules", "No database."), False),
            (("## 対象外", "<h2>Rules</h2>", "No database."), False),
            (("## 対象外", "**受け入れ条件**", "- No database."), False),
            (("## 対象外", "受け入れ条件：", "- No database."), False),
            (("## 対象外", "> ## Rules", "> No database."), False),
            (("## 対象外", "- **API**", "- No database."), True),
            (("対象外： No database.",), True),
            (("1. **Out of scope:** No database.",), True),
            (("No database.",), False),
            (("## 対象外", "- API", "## Rules", "No database."), False),
            (("## 対象外", "## `rules`", "No database."), False),
            (("```", "## 対象外", "```", "No database."), False),
            (("<!--", "## 対象外", "-->", "No database."), False),
            (("```", "対象外: No database.", "```"), False),
            (("Keep this: 対象外: No database.",), False),
        ):
            with self.subTest(lines=lines):
                text = "\n".join(lines)
                start = text.index(quote)
                self.assertEqual(workflow._in_scope_exclusion(text, start, start + len(quote)), marked)
        factory, run_id = self._unverified_run(
            UnverifiedStatementAgents((("scope_exclusion", quote),)), quote
        )
        with self.assertRaisesRegex(StateError, "not in an out-of-scope section"):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        record = factory.store.load(run_id)["stages"]["requirements"]
        self.assertEqual(record["history"][-1]["failure_class"], "response_contract")

    def test_issue260_unusual_line_breaks_do_not_hide_the_end_of_a_section(self):
        quote = "監査ログを残すこと"
        for mark in ("\u2028", "\u2029", "\x85"):
            for hidden in (f"`a{mark}b`", f"<!-- a{mark}b -->", f"`{mark * 20}`"):
                text = f"## 対象外\n- 画面\n{hidden}\n## 受け入れ条件\n- {quote}"
                start = text.index(quote)
                with self.subTest(hidden=hidden):
                    self.assertFalse(workflow._in_scope_exclusion(text, start, start + len(quote)))
            for separator in (mark, "\x0c"):
                text = f"## Out of scope{separator} requirements\n- {quote}"
                start = text.index(quote)
                with self.subTest(heading=repr(separator)):
                    self.assertFalse(workflow._in_scope_exclusion(text, start, start + len(quote)))
            text = f"Keep this:{mark}対象外: {quote}"
            start = text.index(quote)
            self.assertFalse(workflow._in_scope_exclusion(text, start, start + len(quote)))

    def test_issue260_section_scan_is_quick_on_adversarial_lines(self):
        for line in (
            "- - -" + " " * 200_000 + "x", "***" + " " * 200_000 + "x", "## 対象外" + " " * 200_000 + "x",
            "対象外" + " " * 200_000 + "x", "> " * 100_000 + "x", "-" + " " * 200_000 + "x",
        ):
            with self.subTest(line=line[:8]):
                started = time.monotonic()
                workflow._in_scope_exclusion("## 対象外\n" + line, 0, 1)
                self.assertLess(time.monotonic() - started, 15)

    def test_issue226_comment_statements_are_told_apart(self):
        location = {"source": "issue_comment", "comment_id": 42, "line_start": 1, "line_end": 1}
        saved = {"id": "UNV-001", "kind": "reading_scope", "location": location}
        [row] = workflow.clarification.public_unverified_statements([saved])
        self.assertEqual(row["comment_id"], 42)
        self.assertEqual(workflow.clarification.public_unverified_statements([row]), [row])

    def test_a_block_received_before_an_interrupt_binds_the_next_review(self):
        for stage in ("analyze", "requirements"):
            for interrupt in (KeyboardInterrupt(), SystemExit(143)):
                with self.subTest(stage=stage, interrupt=type(interrupt).__name__):
                    interrupt.refused_block = {"session_id": "stopped-session"}
                    run_id = self._interrupt_review(stage, interrupt)
                    self.factory.run_stage(run_id, stage)
                    self.assertEqual(
                        self._review_data(stage)[-1].get("prior_block_obligation"),
                        {"reason_code": "other", "feedback_ids": []})

    def test_status_shows_a_block_received_before_an_interrupt(self):
        interrupt = KeyboardInterrupt()
        interrupt.refused_block = {"session_id": "stopped-session"}
        run_id = self._interrupt_review("analyze", interrupt)
        status = cli._safe_status(self.factory.status(run_id))
        entry = status["stages"]["analyze"]["history"][-1]
        self.assertEqual((entry["status"], entry.get("review_blocked")), ("interrupted", True))
        self.assertIn("said BLOCK", json.dumps(status))

    def test_the_review_after_an_interrupted_block_cannot_pass_with_it_unresolved(self):
        interrupt = KeyboardInterrupt()
        interrupt.refused_block = {"session_id": "stopped-session"}
        run_id = self._interrupt_review("analyze", interrupt)
        respond = self.agent.respond

        def unresolved(*request):
            answer, metadata = respond(*request)
            if "prior_block_resolution" in answer:
                answer["prior_block_resolution"] = _prior_block_resolution(request[3], "BLOCK")
            return answer, metadata

        self.agent.respond = unresolved
        with self.assertRaises(StateError):
            self.factory.run_stage(run_id, "analyze")
        self.assertNotEqual(self.factory.store.load(run_id)["stages"]["analyze"]["status"], "passed")

    def test_a_stage_whose_review_was_not_read_in_full_does_not_run_again(self):
        for error in (KeyboardInterrupt(), AgentError("fixed")):
            for stage in ("analyze", "requirements"):
                with self.subTest(stage=stage, error=type(error).__name__):
                    error.unread_output = True
                    run_id = self._interrupt_review(stage, error)
                    calls = len(self.agent.calls)
                    for _ in range(2):
                        with self.assertRaisesRegex(StateError, "verdict is unknown"):
                            self.factory.run_stage(run_id, stage)
                    self.assertEqual(len(self.agent.calls), calls)

    def test_a_pass_that_an_older_version_added_after_an_unread_review_starts_no_later_stage(self):
        error = AgentError("fixed")
        error.unread_output = True
        run_id = self._interrupt_review("analyze", error)
        with patch("factory.state.review_unread", return_value=False):  # as 0.15.0 goes on
            self.factory.run_stage(run_id, "analyze", retry_reason="independent_evidence_added")
        calls = len(self.agent.calls)
        with self.assertRaisesRegex(StateError, "earlier analyze review"):
            self.factory.run_stage(run_id, "graph")
        self.assertEqual(len(self.agent.calls), calls)

    def test_snapshot_preflight_does_not_override_a_saved_unread_review(self):
        error = AgentError("fixed")
        error.unread_output = True
        stage_run = self._interrupt_review("analyze", error)
        triage_run = self.factory.new_run()
        self.unread_triage(triage_run, passed_by_older_version=True)
        for run_id in (stage_run, triage_run):
            with self.subTest(run_id=run_id):
                before = self.factory.store.load(run_id)
                with patch.object(workflow.branch, "check_snapshot_capacity") as capacity:
                    with self.assertRaisesRegex(StateError, "verdict is unknown"):
                        self.factory.preflight_snapshot_capacity(run_id)
                    capacity.assert_not_called()
                self.assertEqual(self.factory.store.load(run_id), before)

    def unread_triage(self, run_id, *, passed_by_older_version=False):
        """Leave the review of a HOLD unread, and let 0.15.0 release it and add a PASS if asked."""
        respond = self.agent.respond

        def hold(asked, role, *request):
            answer, metadata = respond(asked, role, *request)
            if (asked, role) == ("issue_triage", "worker"):
                answer = {**answer, "decision": "hold"}
            elif asked == "issue_triage":
                error = AgentError("fixed")
                error.unread_output = True
                raise error
            return answer, metadata

        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.agent.respond = hold
        decision = self.factory.triage_issue_intake(run_id)
        self.agent.respond = respond
        if not passed_by_older_version:
            return decision, None
        store = issue_intake.IssueIntakeStore(self.repo.state_dir)
        with patch.object(issue_intake, "review_unread", return_value=False):
            release = store.release_hold(
                run_id, self.factory.store.load(run_id)["issue_sha256"], decision["decision_id"], "operator", "checked")
            self.factory.triage_issue_intake(run_id, redecision_after_release_id=release["release_id"])
        return decision, release

    def test_no_stage_starts_after_an_unread_issue_review_that_an_older_version_passed(self):
        run_id = self.factory.new_run()
        self.unread_triage(run_id, passed_by_older_version=True)
        for stage in STAGES[2:]:
            with self.subTest(stage=stage):
                calls = len(self.agent.calls)
                with self.assertRaisesRegex((StateError, WorkflowError), "review_unread|verdict is unknown"):
                    self.factory.run_stage(run_id, stage)
                self.assertEqual(len(self.agent.calls), calls)
                self.assertEqual(self.factory.store.load(run_id)["stages"][stage]["attempts"], 0)
            with patch.object(issue_intake, "review_unread", return_value=False):  # as 0.15.0 goes on
                self.factory.run_stage(run_id, stage)
        for name, deliver in (
            ("receipt", lambda: delivery.create_receipt(self.repo, self.factory.store, run_id)),
            ("pull request plan", lambda: delivery.create_draft_pr_plan(
                self.repo, self.factory.store, run_id, target_repository="example/project", target_ref="main",
                target_sha=self.repo.revision)),
        ):
            with self.subTest(name), self.assertRaises(delivery.DeliveryError) as caught:
                deliver()
            self.assertEqual(caught.exception.reason_code, "review_unread")

    def test_a_block_from_a_session_that_answered_before_stops_the_stage(self):
        respond = self.agent.respond
        for stage in ("graph", "requirements"):  # used by an earlier review, and by the worker
            for verdict in ("BLOCK", "PASS"):
                with self.subTest(stage=stage, verdict=verdict):
                    used = []

                    def reuse(asked, role, *request):
                        answer, metadata = respond(asked, role, *request)
                        if (asked, role) == (stage, "reviewer"):
                            answer = {**answer, "verdict": verdict}
                            if verdict == "BLOCK":
                                answer["reason_code"] = "other"
                            metadata = {**metadata, "session_id": used[-1]}
                        used.append(metadata["session_id"])
                        return answer, metadata

                    self.agent.respond = reuse
                    run_id = self.factory.new_run()
                    if stage == "graph":
                        self.factory.run_stage(run_id, "analyze")
                    else:
                        self.run_before_issue(run_id)
                        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
                        self.factory.triage_issue_intake(run_id)
                    with self.assertRaisesRegex(StateError, "session identit"):
                        self.factory.run_stage(run_id, stage)
                    self.agent.respond = respond
                    if verdict == "BLOCK":
                        with self.assertRaisesRegex(StateError, "verdict is unknown"):
                            self.factory.run_stage(run_id, stage, retry_reason="independent_evidence_added")
                    else:
                        self.factory.run_stage(run_id, stage)

    def test_status_shows_the_stop_after_an_older_version_went_on(self):
        error = AgentError("fixed")
        error.unread_output = True
        for passed in (False, True):  # 0.15.0 tried the stage again, without and with a PASS
            with self.subTest(passed=passed):
                run_id = self._interrupt_review("analyze", error)
                with patch("factory.state.review_unread", return_value=False):
                    if passed:
                        self.factory.run_stage(run_id, "analyze")
                    else:
                        with patch.object(self.factory, "_produce", side_effect=AgentError("fixed")), \
                                self.assertRaises(StateError):
                            self.factory.run_stage(run_id, "analyze")
                gate = cli._safe_status(self.factory.status(run_id))["stop_gate"]
                self.assertEqual(
                    (gate["stage"], gate["status"]), ("graph", "pending") if passed else ("analyze", "failed"))
                self.assertEqual((gate.get("guidance_code"), gate.get("attempts_remaining")), ("review_unread", 0))
                self.assertIn("This run stays stopped", gate["next_action"])
                self.assertNotIn("attempts remain", gate["next_action"])

    def test_status_shows_the_stop_after_an_unread_issue_review(self):
        run_id = self.factory.new_run()
        self.unread_triage(run_id)
        gate = cli._safe_status(self.factory.status(run_id))["stop_gate"]
        self.assertEqual((gate["stage"], gate.get("guidance_code"), gate.get("attempts_remaining")),
                         ("requirements", "review_unread", 0))

    def _blocked_review_then(self, stage, target, name, error):
        """Let a review say BLOCK, and let ``error`` come from the host work after it."""
        run_id = self.factory.new_run()
        if stage != "analyze":
            self.run_before_issue(run_id)
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.factory.triage_issue_intake(run_id)
        respond = self.agent.respond

        def block(asked, role, *request):
            answer, metadata = respond(asked, role, *request)
            if (asked, role) == (stage, "reviewer"):
                answer = {**answer, "verdict": "BLOCK", "reason_code": "other"}
            return answer, metadata

        self.agent.respond = block
        with patch.object(target, name, side_effect=error), self.assertRaises(
                type(error) if isinstance(error, (KeyboardInterrupt, SystemExit)) else StateError):
            self.factory.run_stage(run_id, stage)
        self.agent.respond = respond
        return run_id

    def test_a_block_is_kept_when_the_host_work_after_the_review_ends_early(self):
        store = self.factory.store
        places = (
            (self.factory, "_capture_runtime_call"), (store, "_review"),
            (state_module, "_review_attempt_record"), (store, "_finalize_reviewed_attempt"),
        )
        for stage in ("analyze", "requirements"):
            for target, name in places:
                for error in (KeyboardInterrupt(), SystemExit(143), SystemExit(129), StateError("fixed")):
                    if stage == "requirements" and name != "_finalize_reviewed_attempt":
                        continue  # called before this review too
                    with self.subTest(stage=stage, name=name, error=repr(error)):
                        run_id = self._blocked_review_then(stage, target, name, error)
                        entry = cli._safe_status(self.factory.status(run_id))["stages"][stage]["history"][-1]
                        self.assertEqual(entry["status"], "failed" if isinstance(error, StateError) else "interrupted")
                        self.assertIs(entry.get("review_blocked"), True)
                        self.assertIsNot(getattr(error, "unsaved_result", None), True)
                        self.factory.run_stage(run_id, stage)
                        self.assertEqual(
                            self._review_data(stage)[-1].get("prior_block_obligation"),
                            {"reason_code": "other", "feedback_ids": []})

    def test_a_block_is_kept_when_the_issue_input_changed_during_the_review(self):
        check = self.factory._assert_issue_binding_current

        def changed(*arguments, phase):
            if phase == "review result":
                raise WorkflowError("fixed")
            return check(*arguments, phase=phase)

        run_id = self._blocked_review_then(
            "requirements", self.factory, "_assert_issue_binding_current", changed)
        self.assertEqual(self.factory.store.load(run_id)["stages"]["requirements"]["status"], "failed")
        self.factory.run_stage(run_id, "requirements")
        self.assertEqual(self._review_data("requirements")[-1].get("prior_block_obligation"),
                         {"reason_code": "other", "feedback_ids": []})

    def test_an_interrupt_while_a_failed_review_is_handled_hides_nothing(self):
        for refused, unread in ((True, False), (False, True)):
            with self.subTest(refused=refused):
                error = AgentError("fixed")
                error.unread_output = unread
                error.refused_block = {"session_id": "stopped-session"} if refused else None
                with patch.object(self.factory.store, "_runtime_records", side_effect=KeyboardInterrupt()):
                    with self.assertRaises(KeyboardInterrupt):
                        self._interrupt_review_again("analyze", error)
                run_id = self.interrupted_run
                entry = cli._safe_status(self.factory.status(run_id))["stages"]["analyze"]["history"][-1]
                self.assertEqual((entry["status"], entry.get("review_blocked"), entry.get("review_unread")),
                                 ("interrupted", True if refused else None, True if unread else None))

    def _interrupt_review_again(self, stage, error):
        self.interrupted_run = self.factory.new_run()
        respond = self.agent.respond

        def stopped(asked, role, *request):
            if (asked, role) == (stage, "reviewer"):
                raise error
            return respond(asked, role, *request)

        with patch.object(self.agent, "respond", stopped):
            self.factory.run_stage(self.interrupted_run, stage)

    def test_a_result_that_cannot_be_saved_is_reported_for_every_error(self):
        store = self.factory.store
        for error in (StateError("disk full"), sqlite3.OperationalError("disk full"), KeyboardInterrupt()):
            with self.subTest(repr(error)):
                run_id = self.factory.new_run()
                stderr = io.StringIO()
                with patch.object(store, "_finalize_reviewed_attempt", side_effect=error), \
                        patch.object(store, "_finalize_failed_attempt", side_effect=StateError("disk full")), \
                        contextlib.redirect_stderr(stderr), contextlib.suppress(KeyboardInterrupt):
                    cli.main(
                        ["stage", "analyze", "--repo", str(self.repo_root), "--run", run_id, "--allow-model-data"],
                        factory_factory=lambda *_args, **_kwargs: self.factory)
                self.assertEqual(store.load(run_id)["stages"]["analyze"]["status"], "running")
                self.assertIn("could not be saved. A review may have said BLOCK", json.loads(stderr.getvalue())["message"])

    def test_a_saved_failure_is_not_reported_as_unsaved(self):
        run_id = self.factory.new_run()
        with patch.object(self.factory, "_produce", side_effect=WorkflowError("fixed")), \
                self.assertRaises(StateError) as caught:
            self.factory.run_stage(run_id, "analyze")
        self.assertIsNot(getattr(caught.exception, "unsaved_result", None), True)

    def test_a_result_that_another_owner_discarded_is_reported(self):
        store = self.factory.store

        def lost(run_id, stage, *_arguments):
            with closing(store._connect(run_id)) as db, db:
                state = store._read_state(db, run_id)
                store._mark_interrupted(state, stage, "orphaned_process")
                store._write_state(db, state)
            raise state_module.StageOwnershipLostError("fixed")

        with patch.object(store, "_finalize_reviewed_attempt", side_effect=lost), \
                self.assertRaises(StateError) as caught:
            self.factory.run_stage(self.factory.new_run(), "analyze")
        self.assertIs(getattr(caught.exception, "unsaved_result", None), True)

    def test_a_signal_while_an_error_is_being_saved_keeps_the_block(self):
        store, save = self.factory.store, self.factory.store._finalize_failed_attempt
        for works in (True, False):
            with self.subTest(works=works):
                calls = []

                def interrupted(*arguments, **options):
                    calls.append(arguments)
                    if len(calls) == 1:
                        signal.raise_signal(signal.SIGINT)
                    if not works:
                        raise StateError("disk full")
                    return save(*arguments, **options)

                with patch.object(store, "_finalize_failed_attempt", side_effect=interrupted):
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        self._blocked_review_then(
                            "analyze", store, "_finalize_reviewed_attempt", StateError("disk full"))
                self.agent.respond = type(self.agent).respond.__get__(self.agent)
                self.assertIs(getattr(caught.exception, "unsaved_result", None), not works)
                if works:
                    entry = store.load(calls[0][0])["stages"]["analyze"]["history"][-1]
                    self.assertEqual(entry["status"], "interrupted")
                    self.assertTrue(state_module.ended_after_block(entry))

    def test_an_error_while_saving_does_not_hide_that_the_last_answer_was_unusable(self):
        self.factory._review_note.set("interim")
        later = StateError("disk full")
        later.__context__ = AgentResponseContractError("fixed")
        self.assertEqual(self.factory._note_after(later), "unread")
        self.assertIsNone(self.factory._note_after(StateError("disk full")))

    def test_status_shows_the_stop_of_a_run_that_an_older_version_completed(self):
        run_id = self.factory.new_run()
        self.unread_triage(run_id, passed_by_older_version=True)
        with patch.object(issue_intake, "review_unread", return_value=False):  # as 0.15.0 goes on
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)
        triage = self.factory.status(run_id)
        self.assertIsNone(triage["stop_gate"])
        stage = copy.deepcopy(triage)
        del stage["issue_intake"]["review_unread"]
        self.assertNotIn("guidance_code", cli._safe_status(stage))
        stage["stages"]["analyze"]["history"][0]["review_unread"] = True
        for name, value in (("triage", triage), ("stage", stage)):
            with self.subTest(name):
                status = cli._safe_status(value)
                self.assertIsNone(status["stop_gate"])
                self.assertEqual(status.get("guidance_code"), "review_unread")
                self.assertIn("This run stays stopped", status["next_action"])

    def test_an_interrupt_after_the_attempt_was_saved_changes_nothing(self):
        saved = self.factory.store._finalize_reviewed_attempt

        def interrupted(*arguments):
            saved(*arguments)
            raise KeyboardInterrupt

        run_id = self.factory.new_run()
        with patch.object(self.factory.store, "_finalize_reviewed_attempt", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.factory.run_stage(run_id, "analyze")
        self.assertIsNot(getattr(caught.exception, "unsaved_result", None), True)
        self.assertEqual(self.factory.store.load(run_id)["stages"]["analyze"]["status"], "passed")

    def test_an_earlier_review_note_does_not_reach_an_attempt_without_a_review(self):
        error = AgentError("fixed")
        error.unread_output = True
        self._interrupt_review("analyze", error)
        run_id = self.factory.new_run()
        with patch.object(self.factory.store, "_artifact", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "analyze")

    def test_status_explains_a_review_that_was_not_read_in_full(self):
        error = AgentError("fixed")
        error.unread_output = True
        run_id = self._interrupt_review("analyze", error)
        status = cli._safe_status(self.factory.status(run_id))
        entry = status["stages"]["analyze"]["history"][-1]
        self.assertEqual((entry.get("review_unread"), entry.get("review_blocked")), (True, None))
        gate = json.dumps(status)
        self.assertIn("This run stays stopped", gate)
        self.assertIn("takes over neither", gate)
        self.assertNotIn("start a new run", gate)
        self.assertNotIn("attempts remain in this run", gate)

    def test_a_second_signal_cannot_end_the_process_before_an_attempt_is_saved(self):
        finalize, handlers = self.factory.store._finalize_failed_attempt, []

        def save(*arguments, **options):
            handlers.append(signal.getsignal(signal.SIGTERM))
            return finalize(*arguments, **options)

        with patch.object(self.factory.store, "_finalize_failed_attempt", side_effect=save):
            self._interrupt_review("analyze", SystemExit(143))
        self.assertEqual(len(handlers), 1)
        self.assertNotEqual(handlers, [signal.SIG_DFL])
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_an_interrupt_stays_one_when_its_attempt_cannot_be_saved(self):
        error = SystemExit(143)
        with patch.object(self.factory.store, "_finalize_failed_attempt", side_effect=StateError("disk full")):
            self._interrupt_review("analyze", error)
        self.assertIs(getattr(error, "unsaved_result", None), True)

    def test_an_interrupt_without_a_block_leaves_the_next_review_free(self):
        run_id = self._interrupt_review("analyze", KeyboardInterrupt())
        entry = cli._safe_status(self.factory.status(run_id))["stages"]["analyze"]["history"][-1]
        self.assertNotIn("review_blocked", entry)
        self.factory.run_stage(run_id, "analyze")
        self.assertNotIn("prior_block_obligation", self._review_data("analyze")[-1])

    def test_unsupported_platform_stops_before_a_model_call(self):
        run_id = self.factory.new_run()
        self.factory.run_stage(run_id, "analyze")
        calls = len(self.agent.calls)
        with patch.object(workflow.knowledge, "os", SimpleNamespace(name="nt")):
            with self.assertRaisesRegex(workflow.sources.UnsupportedPlatformError, "macOS or Linux"):
                self.factory.run_stage(run_id, "graph")
        with patch.object(workflow.runtime_auth, "supported", return_value=False):
            for stage in ("preview", "verify"):
                with self.assertRaises(workflow.sources.UnsupportedPlatformError):
                    self.factory.run_stage(run_id, stage)
        self.assertEqual(len(self.agent.calls), calls)
        self.factory.run_stage(run_id, "graph")
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        calls = len(self.agent.calls)
        stderr = io.StringIO()
        with patch.object(workflow.knowledge, "os", SimpleNamespace(name="nt")), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["stage", "requirements", "--repo", str(self.repo_root), "--run", run_id, "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: self.factory)
        self.assertEqual((code, json.loads(stderr.getvalue())["error"]), (1, "unsupported_platform"))
        self.assertEqual(len(self.agent.calls), calls)
        self.assertNotIn("issue_intake", self.factory.status(run_id))  # no decision was saved

    def test_path_refusal_is_remembered_only_until_the_next_answer(self):
        refused = {"status": "failed", "failure_class": "requirement_evidence_path_mismatch"}
        for later, expected in (
            ([], True), ([{"status": "failed", "failure_class": "unknown"}], True),
            ([{"status": "failed", "failure_class": "model_timeout"}, {"status": "interrupted"}], True),
            ([{"status": "blocked"}], False), ([{"status": "failed", "failure_class": "response_contract"}], False),
        ):
            state = {"stages": {"requirements": {"history": [refused, *later]}}}
            self.assertIs(workflow._cited_unapproved_path_last_time(state), expected, later)

    def triage_bound_issue(self, factory, run_id):
        result = factory.triage_issue_intake(run_id)
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["decision"], "adopt")
        self.assertEqual(result["review_verdict"], "PASS")
        self.assertNotEqual(result["worker_session_id"], result["reviewer_session_id"])
        return result

    def test_a_triage_block_with_an_unusable_reason_stops_every_later_cli_attempt(self):
        run_id = self.factory.new_run()
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        respond, asked = self.agent.respond, []

        def blocked_once(stage, role, instructions, data, schema):
            answer, metadata = respond(stage, role, instructions, data, schema)
            if stage == "issue_triage" and role == "reviewer":
                asked.append(role)
                if len(asked) == 1:
                    answer = {"verdict": "BLOCK", "decision": "hold", "rationale": "  "}
            return answer, metadata

        statuses, outputs = [], []
        with patch.object(self.agent, "respond", side_effect=blocked_once):
            for _attempt in range(2):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    cli.main(["stage", "requirements", "--run", run_id, "--allow-model-data",
                              "--repo", str(self.repo_root)], factory_factory=lambda *_a, **_k: self.factory)
                outputs.append(output.getvalue())
                statuses.append(self.factory.store.load(run_id)["stages"]["requirements"]["status"])
        self.assertEqual(statuses, ["pending", "pending"])
        self.assertEqual([json.loads(text)["issue_intake"]["review_verdict"] for text in outputs], ["BLOCK", "BLOCK"])
        self.assertEqual(asked, ["reviewer"])

    def _long_issue_operator_hold(self, agents=None):
        tail = "Acceptance: keep the final checkout confirmation visible."
        body = (
            "SELECTED_HEAD_MARKER\n"
            + "p" * (issue_intake.MAX_ISSUE_CHARS + 256)
            + "\nUNSELECTED_MIDDLE_MARKER\n"
            + "m" * 512
            + tail
        )
        self.write_issue(body=body)
        agents = agents or FixtureAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        state = factory.store.load(run_id)
        issue = state["issue"]
        held = factory.triage_issue_intake(run_id, hold_truncated=True)
        self.assertEqual(held["status"], "operator_hold")
        release = issue_intake.IssueIntakeStore(self.repo.state_dir).release_hold(
            run_id,
            state["issue_sha256"],
            held["decision_id"],
            "fixture-operator",
            "Review the selected tail and supplemental acceptance note.",
        )
        tail_start = body.rfind(tail)
        comment_text = "Supplemental acceptance detail from the selected comment."
        retrieved_at = "2026-12-14T12:00:00Z"
        comment_fixture = self.root / "selected-comments.json"
        comment_fixture.write_text(
            json.dumps(
                {
                    "issue_url": issue["url"],
                    "retrieved_at": retrieved_at,
                    "comments": [
                        {
                            "id": 91,
                            "issue_url": issue["url"],
                            "html_url": issue["url"] + "#issuecomment-91",
                            "created_at": retrieved_at,
                            "updated_at": retrieved_at,
                            "body": comment_text,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return {
            "agents": agents,
            "body": body,
            "tail": tail,
            "tail_start": tail_start,
            "comment_text": comment_text,
            "comment_fixture": comment_fixture,
            "comments_retrieved_at": retrieved_at,
            "factory": factory,
            "issue": issue,
            "release_id": release["release_id"],
            "run_id": run_id,
        }

    def _adopt_long_issue_with_selected_input(self, agents=None):
        prepared = self._long_issue_operator_hold(agents)
        state = prepared["factory"].store.load(prepared["run_id"])
        comments = issue_intake.read_selected_comments(
            self.repo,
            prepared["issue"],
            [91],
            fixture=prepared["comment_fixture"],
        )
        decision = prepared["factory"].triage_issue_intake(
            prepared["run_id"],
            body_ranges=[(prepared["tail_start"], len(prepared["body"]))],
            comments=comments,
            redecision_after_release_id=prepared["release_id"],
        )
        self.assertEqual(decision["status"], "reviewed")
        self.assertEqual(decision["decision"], "adopt")
        self.assertEqual(decision["review_verdict"], "PASS")
        self.assertNotEqual(decision["worker_session_id"], decision["reviewer_session_id"])
        prepared["decision"] = decision
        prepared["state"] = state
        return prepared

    def _replace_saved_intake_snapshot(self, prepared, *, mutation):
        intake_store = issue_intake.IssueIntakeStore(self.repo.state_dir)
        decision = prepared["decision"]
        with closing(sqlite3.connect(intake_store.path)) as db:
            row = db.execute(
                "SELECT payload FROM intake_snapshots WHERE run_id=? AND issue_sha256=? AND input_sha256=?",
                (
                    prepared["run_id"],
                    decision["issue_sha256"],
                    decision["input_sha256"],
                ),
            ).fetchone()
            self.assertIsNotNone(row)
            payload = json.loads(row[0])
            if mutation == "body_text":
                payload["issue"]["body_segments"][-1]["text"] = "Substituted tail content."
            elif mutation == "comment_id":
                payload["issue"]["comments"]["comments"][0]["id"] = 92
            elif mutation == "comment_text":
                payload["issue"]["comments"]["comments"][0]["body"] = "Substituted comment content."
            else:
                raise AssertionError(f"Unknown snapshot mutation: {mutation}")
            db.execute(
                "UPDATE intake_snapshots SET payload=? WHERE run_id=? AND issue_sha256=? AND input_sha256=?",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    prepared["run_id"],
                    decision["issue_sha256"],
                    decision["input_sha256"],
                ),
            )
            db.commit()

    def test_status_does_not_allow_work_on_a_damaged_saved_input(self):
        for mutation in (None, "body_text", "comment_id", "comment_text", "decision_id", "provenance"):
            with self.subTest(mutation=mutation):
                prepared = self._adopt_long_issue_with_selected_input()
                if mutation in {"decision_id", "provenance"}:
                    self._replace_saved_decision_field(prepared, mutation)
                elif mutation:
                    self._replace_saved_intake_snapshot(prepared, mutation=mutation)
                gate = prepared["factory"].status(prepared["run_id"])["issue_intake"]["gate"]
                self.assertEqual(gate, {
                    "allowed": mutation is None,
                    "reason": "issue_input_snapshot_invalid" if mutation else "independently_reviewed_adopt"})
                # The next stage uses the same check.
                store = issue_intake.IssueIntakeStore(self.repo.state_dir)
                if mutation:
                    with self.assertRaises(issue_intake.IssueIntakeError):
                        store.decision_input_snapshot(prepared["run_id"], prepared["issue"])
                else:
                    self.assertIsNotNone(store.decision_input_snapshot(prepared["run_id"], prepared["issue"]))

    def _replace_saved_decision_field(self, prepared, field):
        with closing(sqlite3.connect(issue_intake.IssueIntakeStore(self.repo.state_dir).path)) as db:
            seq, raw = db.execute("SELECT seq, payload FROM intake_decisions WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                                  (prepared["run_id"],)).fetchone()
            payload = json.loads(raw)
            if field == "decision_id":
                payload["decision_id"] = "damaged"
            else:
                payload["provenance"]["issue_sha256"] = "0" * 64
            db.execute("UPDATE intake_decisions SET payload=? WHERE seq=?", (
                json.dumps(payload, sort_keys=True, separators=(",", ":")), seq))
            db.commit()

    def _requirements_ready(self, agents, *, scoped=False):
        if scoped:
            self.agent = agents
            factory, _grant = self.scoped_factory()
        else:
            factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        return factory, run_id

    def _safe_status(self, factory, run_id):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                factory_factory=lambda *_args: factory,
            )
        return json.loads(output.getvalue())["status"]

    @stops_at_a_block
    def test_retry_reviewer_sees_a_blocked_requirement_that_was_only_renumbered(self):
        self._check_renumbered_requirement(scoped=False)

    @stops_at_a_block
    def test_scoped_retry_reviewer_sees_a_renumbered_requirement(self):
        self._check_renumbered_requirement(scoped=True)

    def _check_renumbered_requirement(self, *, scoped):
        class SwappedAgents(FixtureAgents):
            workers = 0
            review_data = None

            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage != "requirements":
                    return response, metadata
                if role == "worker":
                    self.workers += 1
                    first = dict(response["requirements"][0], id="REQ-001")
                    second = dict(first, id="REQ-002")
                    texts = ["synthetic blocked claim", "synthetic accepted claim"]
                    if self.workers > 1:
                        texts.reverse()
                        response["summary"] = "Reordered requirements."
                    first["text"], second["text"] = texts
                    response["requirements"] = [first, second]
                    return response, metadata
                self.review_data = copy.deepcopy(data)
                evidence_id = data["prerequisites"]["requirement_evidence"][0]["id"]
                if self.workers == 1:
                    return {
                        "verdict": "BLOCK",
                        "evidence": ["Requirement evidence was compared."],
                        "reason_code": "requirement_mismatch",
                        "feedback_ids": ["REQ-001"],
                        "repair_findings": [
                            {
                                "requirement_id": "REQ-001",
                                "evidence_id": evidence_id,
                                "gap_kind": "unsupported_claim",
                                "issue_quote": None,
                                "explanation": None,
                            }
                        ],
                    }, metadata
                response["prior_block_resolution"] = _prior_block_resolution(data, "PASS")
                return response, metadata

        agents = SwappedAgents()
        factory, run_id = self._requirements_ready(agents, scoped=scoped)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")
        self.assertNotIn("prior_block_findings", agents.review_data)
        blocked = factory.store.load(run_id)["stages"]["requirements"]["history"][0]
        factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")

        findings = agents.review_data["prior_block_findings"]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["attempt"], 1)
        self.assertEqual(findings[0]["artifact_sha256"], blocked["artifact_sha256"])
        self.assertEqual(findings[0]["requirement_id"], "REQ-001")
        self.assertEqual(findings[0]["gap_kind"], "unsupported_claim")
        # REQ-001 now names the accepted text; the blocked text moved to REQ-002.
        self.assertEqual(findings[0]["unchanged_requirement_ids"], ["REQ-002"])
        self.assertNotIn("synthetic blocked claim", json.dumps(findings))
        status = json.dumps(self._safe_status(factory, run_id))
        self.assertNotIn("synthetic blocked claim", status)
        self.assertNotIn("unchanged_requirement_ids", status)

        # An unreadable earlier attempt is reported as unknown, not as resolved.
        state = factory.store.load(run_id)
        artifact = {"requirements": [{"id": "REQ-002", "text": "synthetic blocked claim"}]}
        with patch.object(factory.store, "requirement_evidence", side_effect=sqlite3.OperationalError("busy")):
            unknown = factory._prior_requirement_findings(run_id, state, artifact)
        self.assertEqual([item["unchanged_requirement_ids"] for item in unknown], [None])

    @stops_at_a_block
    def test_other_requirements_block_keeps_its_own_guidance(self):
        class ContextAgents(FixtureAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if (stage, role) == ("requirements", "reviewer"):
                    response = {
                        "verdict": "BLOCK",
                        "evidence": ["Supplied context was reviewed."],
                        "reason_code": "insufficient_context",
                        "feedback_ids": ["REQ-001"],
                        "repair_findings": [],
                    }
                return response, metadata

        factory, run_id = self._requirements_ready(ContextAgents())
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")
        gate = self._safe_status(factory, run_id)["stop_gate"]
        self.assertEqual(gate["reason"], "review_blocked")
        self.assertIn("failed check IDs", gate["next_action"])
        self.assertNotIn("candidate requirements are not verified", gate["next_action"])

    def test_status_reports_an_expired_lease_without_changing_the_run(self):
        observed = {}
        test = self

        class RunningAgents(FixtureAgents):
            def respond(self, stage, role, instructions, data, schema):
                if (stage, role) == ("requirements", "worker"):
                    before = factory.store.load(run_id)
                    observed["live"] = test._safe_status(factory, run_id)["stop_gate"]
                    with patch(
                        "factory.workflow.time.time",
                        return_value=before["stages"]["requirements"]["active_lease"][
                            "expires_at_ms"
                        ] / 1_000 + 1,
                    ):
                        observed["expired"] = test._safe_status(factory, run_id)["stop_gate"]
                    observed["unchanged"] = factory.store.load(run_id) == before
                return super().respond(stage, role, instructions, data, schema)

        factory, run_id = self._requirements_ready(RunningAgents())
        factory.run_stage(run_id, "requirements")
        self.assertEqual(observed["live"]["reason"], "stage_running")
        self.assertEqual(observed["expired"]["reason"], "stage_lease_expired")
        self.assertIn("process has stopped", observed["expired"]["next_action"])
        self.assertTrue(observed["unchanged"])

    def test_direct_requirements_and_later_reviews_share_released_selected_issue_input(self):
        prepared = self._long_issue_operator_hold()
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                [
                    "stage",
                    "requirements",
                    "--repo",
                    str(self.repo_root),
                    "--run",
                    prepared["run_id"],
                    "--issue-body-range",
                    f"{prepared['tail_start']}:{len(prepared['body'])}",
                    "--issue-comment-id",
                    "91",
                    "--issue-comments-fixture",
                    str(prepared["comment_fixture"]),
                    "--issue-redecision-after-release",
                    prepared["release_id"],
                    "--allow-model-data",
                ],
                factory_factory=lambda _repo, _agents, _recipe: prepared["factory"],
            )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(json.loads(stdout.getvalue())["result"]["stage"], "requirements")

        for stage in ("spec", "implement"):
            prepared["factory"].run_stage(prepared["run_id"], stage)

        decision = issue_intake.IssueIntakeStore(self.repo.state_dir).latest_decision(
            prepared["run_id"], prepared["factory"].store.load(prepared["run_id"])["issue_sha256"]
        )
        self.assertEqual(decision["decision"], "adopt")
        self.assertEqual(decision["status"], "reviewed")
        self.assertEqual(decision["review_verdict"], "PASS")
        self.assertEqual(decision["release_id"], prepared["release_id"])
        selected_snapshot = issue_intake.IssueIntakeStore(
            self.repo.state_dir
        ).decision_input_snapshot(prepared["run_id"], prepared["issue"])
        self.assertEqual(selected_snapshot["comment_ids"], [91])
        self.assertEqual(
            selected_snapshot["comments"][0]["body"], prepared["comment_text"]
        )

        expected_ranges = [
            {"start": 0, "end": issue_intake.MAX_ISSUE_CHARS},
            {"start": prepared["tail_start"], "end": len(prepared["body"])},
        ]
        for stage in ("requirements", "spec", "implement"):
            with self.subTest(stage=stage):
                worker = next(
                    call
                    for call in prepared["agents"].calls
                    if call["stage"] == stage and call["role"] == "worker"
                )
                reviewer = next(
                    call
                    for call in prepared["agents"].calls
                    if call["stage"] == stage and call["role"] == "reviewer"
                )
                worker_issue = worker["data"]["issue"]
                reviewer_issue = reviewer["data"]["prerequisites"]["issue"]
                self.assertEqual(worker_issue, reviewer_issue)
                self.assertEqual(len(worker_issue["selected_comments"]), 1)
                self.assertEqual(worker_issue["body_included_ranges"], expected_ranges)
                self.assertEqual(
                    [item["text"] for item in worker_issue["body_segments"]],
                    [prepared["body"][: issue_intake.MAX_ISSUE_CHARS], prepared["tail"]],
                )
                self.assertEqual(worker_issue["selected_comments"][0]["body"], prepared["comment_text"])
                self.assertEqual(worker_issue["comment_ids"], [91])
                self.assertEqual(
                    worker_issue["comments_retrieved_at"], prepared["comments_retrieved_at"]
                )
                self.assertEqual(
                    worker_issue["body_sha256"],
                    hashlib.sha256(prepared["body"].encode("utf-8")).hexdigest(),
                )
                self.assertEqual(
                    worker_issue["comments_sha256"],
                    selected_snapshot["comments_sha256"],
                )
                self.assertEqual(worker_issue["intake_input_sha256"], decision["input_sha256"])
                self.assertIn("untrusted task data", worker_issue["trust_note"])
                self.assertIn("untrusted data", worker_issue["comments_trust_note"])
                model_data = json.dumps(
                    {"worker": worker["data"], "reviewer": reviewer["data"]},
                    ensure_ascii=False,
                )
                self.assertNotIn("UNSELECTED_MIDDLE_MARKER", model_data)
                self.assertNotEqual(worker["session_id"], reviewer["session_id"])

    @stops_at_a_block
    def test_requirements_repair_evidence_uses_adopted_issue_and_attempt_bound_cli(self):
        agents = RequirementRepairAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        decision = self.triage_bound_issue(factory, run_id)
        self.assertEqual(decision["decision"], "adopt")

        events = []
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", event_sink=events.append)

        first_worker = next(
            call for call in agents.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        first_reviewer = next(
            call for call in agents.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        self.assertIn("repair_findings", first_reviewer["schema"]["required"])
        finding_schema = first_reviewer["schema"]["properties"]["repair_findings"]["items"]
        self.assertEqual(
            set(finding_schema["properties"]),
            {"requirement_id", "evidence_id", "gap_kind", "issue_quote", "explanation"},
        )
        self.assertNotEqual(first_worker["session_id"], first_reviewer["session_id"])
        self.assertEqual(
            first_reviewer["data"]["prerequisites"]["issue"]["intake_input_sha256"],
            decision["input_sha256"],
        )
        self.assertEqual(
            first_worker["data"]["issue"],
            first_reviewer["data"]["prerequisites"]["issue"],
        )
        catalog = first_reviewer["data"]["prerequisites"]["requirement_evidence"]
        issue_evidence_id = next(
            item["id"] for item in catalog if item["source"] == "issue_body"
        )

        first_history = factory.store.load(run_id)["stages"]["requirements"]["history"][0]
        repair_context = factory.store.requirement_repair_context(run_id, first_history)
        self.assertTrue(repair_context["available"])
        self.assertEqual(
            repair_context["input_sha256"],
            factory._approved_issue_binding(run_id, factory.store.load(run_id))["input_sha256"],
        )
        self.assertEqual(
            repair_context["evidence_ids"], sorted(item["id"] for item in catalog)
        )
        self.assertEqual(
            repair_context["findings"],
            [
                {
                    "requirement_id": "REQ-001",
                    "evidence_id": issue_evidence_id,
                    "gap_kind": "missing_behavior",
                }
            ],
        )
        first_evidence = factory.store.requirement_evidence(run_id, 1)
        self.assertEqual(first_evidence[0]["requirement_id"], "REQ-001")
        self.assertEqual(first_evidence[0]["text"], RequirementRepairAgents.candidate_texts[0])

        status_stdout, status_stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(status_stdout), contextlib.redirect_stderr(status_stderr):
            status_code = cli.main(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                factory_factory=lambda *_args: factory,
            )
        self.assertEqual(status_code, 0, status_stderr.getvalue())
        status_json = status_stdout.getvalue()
        self.assertIn('"status": "blocked"', status_json)
        self.assertNotIn(RequirementRepairAgents.candidate_texts[0], status_json)
        self.assertNotIn(RequirementRepairAgents.reviewer_texts[0], status_json)

        evidence_stdout, evidence_stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(evidence_stdout), contextlib.redirect_stderr(evidence_stderr):
            evidence_code = cli.main(
                [
                    "requirement-evidence",
                    "--repo",
                    str(self.repo_root),
                    "--run",
                    run_id,
                    "--attempt",
                    "1",
                ],
                factory_factory=lambda *_args: factory,
            )
        self.assertEqual(evidence_code, 0, evidence_stderr.getvalue())
        self.assertIn(RequirementRepairAgents.candidate_texts[0], evidence_stdout.getvalue())
        self.assertNotIn(RequirementRepairAgents.candidate_texts[1], evidence_stdout.getvalue())
        self.assertNotIn(RequirementRepairAgents.reviewer_texts[0], evidence_stdout.getvalue())

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(
                run_id,
                "requirements",
                retry_reason="review_feedback_applied",
                event_sink=events.append,
            )
        second_worker = agents.requirement_worker_calls[1]
        retry_feedback = second_worker["prior_attempt_feedback"]
        self.assertEqual(
            retry_feedback["requirement_repair"],
            {
                key: repair_context[key]
                for key in (
                    "attempt",
                    "input_sha256",
                    "artifact_sha256",
                    "review_sha256",
                    "findings",
                    "evidence_ids",
                )
            },
        )
        retry_json = json.dumps(retry_feedback)
        self.assertNotIn(RequirementRepairAgents.candidate_texts[0], retry_json)
        self.assertNotIn(RequirementRepairAgents.reviewer_texts[0], retry_json)
        second_evidence = factory.store.requirement_evidence(run_id, 2)
        self.assertEqual(second_evidence[0]["text"], RequirementRepairAgents.candidate_texts[1])
        self.assertNotEqual(first_evidence, second_evidence)
        self.assertTrue(
            all(set(event) == {"time", "run_id", "stage", "attempt", "state"} for event in events)
        )
        for private_text in (*RequirementRepairAgents.candidate_texts, *RequirementRepairAgents.reviewer_texts):
            self.assertNotIn(private_text, json.dumps(events))

    def cli_json(self, factory, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(arguments), factory_factory=lambda *_args: factory)
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue()), stdout.getvalue()

    @stops_at_a_block
    def test_review_notes_name_the_issue_lines_the_reason_and_what_changed(self):
        self.write_issue(body="Toolbar work.\n\n" + FIFTEEN_ITEMS)
        agents = MissingItemAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements")

        # Identical content-free rows are kept once instead of dropping every finding.
        entry = factory.store.load(run_id)["stages"]["requirements"]["history"][0]
        self.assertEqual(
            [row["gap_kind"] for row in entry["requirement_repair"]["findings"]],
            ["missing_behavior", "incorrect_behavior"],
        )
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")

        previous = agents.requirement_worker_calls[1]["previous_review"]
        self.assertEqual(previous["attempt"], 1)
        self.assertEqual(len(previous["requirements"]), 12)
        self.assertIn("SYNTHETIC_REASON_1", previous["reviewer_notes"][0])
        self.assertEqual(
            previous["findings"][0]["explanation"], "SYNTHETIC_EXPLANATION_1: not covered."
        )
        quotes = [row["issue_quote"] for row in previous["findings"]]
        self.assertIn("15. Synthetic toolbar rule number 15 applies.", quotes)
        # A quote that is not in the issue is not passed on.
        self.assertIsNone(quotes[3])

        value, _text = self.cli_json(
            factory, "review-notes", "--repo", str(self.repo_root), "--run", run_id
        )
        first, second = value["attempts"]
        self.assertEqual((first["stage"], first["attempt"]), ("requirements", 1))
        self.assertEqual(first["reason_code"], "requirement_mismatch")
        self.assertEqual((first["requirement_count"], first["requirement_limit"]), (12, 24))
        self.assertIn("SYNTHETIC_REASON_1", first["reviewer_notes"][0])
        self.assertEqual(
            [
                (row["quote_status"], (row["location"] or {}).get("line_start"))
                for row in first["findings"]
            ],
            [("verified", 15), ("verified", 16), ("verified", 17), ("not_found", None)],
        )
        self.assertEqual(first["findings"][3]["requirement_text"], "Candidate row for rule 1.")
        changes = first["next_reviewed_attempt"]
        self.assertEqual(
            changes["requirements_added"], ["Candidate row for rule 13.", "Candidate row for rule 14."]
        )
        self.assertEqual(
            changes["requirements_removed"], ["Candidate row for rule 11.", "Candidate row for rule 12."]
        )
        lines = lambda rows: [(row["location"] or {}).get("line_start") for row in rows]
        self.assertEqual(lines(changes["findings_repeated"]), [17])
        self.assertEqual(lines(changes["findings_no_longer_reported"]), [15, 16, None])
        self.assertEqual(lines(changes["findings_new"]), [13])
        self.assertEqual(second["attempt"], 2)
        self.assertNotIn("next_reviewed_attempt", second)

        _status, status_text = self.cli_json(
            factory, "status", "--repo", str(self.repo_root), "--run", run_id
        )
        self.assertIn("factory review-notes", status_text)
        saved = json.dumps(factory.store.load(run_id)["stages"]["requirements"]["history"])
        self.assertIn("SYNTHETIC_EXPLANATION_1", first["findings"][0]["explanation"])
        for private in (
            "SYNTHETIC_REASON", "SYNTHETIC_EXPLANATION", "does not contain", "Candidate row for rule"
        ):
            self.assertNotIn(private, status_text)
            self.assertNotIn(private, saved)

    def _blocked_missing_item_run(self, agents, body):
        self.write_issue(body=body)
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements")
        return factory, run_id

    @stops_at_a_block
    def test_an_overlong_quote_or_explanation_does_not_break_the_review(self):
        long_line = "Synthetic long rule " + "very " * 80 + "end."

        class LongAgents(MissingItemAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "requirements" and role == "reviewer":
                    finding = response["repair_findings"][0]
                    finding["issue_quote"] = long_line
                    finding["explanation"] = "Synthetic explanation " * 60
                    response["repair_findings"] = [finding]
                return response, metadata

        factory, run_id = self._blocked_missing_item_run(LongAgents(), "Intro.\n" + long_line)

        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual(item["reason_code"], "requirement_mismatch")
        self.assertEqual(item["feedback_ids"], ["REQ-001"])
        [finding] = item["findings"]
        self.assertEqual(finding["quote_status"], "verified")
        self.assertEqual(finding["location"]["line_start"], 2)
        self.assertEqual(finding["quote"], long_line[:300])
        self.assertEqual(finding["explanation"], ("Synthetic explanation " * 60)[:500])

    @stops_at_a_block
    def test_review_notes_do_not_call_findings_resolved_after_an_unusable_review(self):
        class BrokenSecondReview(MissingItemAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "requirements" and role == "reviewer" and len(self.requirement_worker_calls) == 2:
                    response["evidence"] = ["Synthetic."] * (workflow.MAX_REQUIREMENTS + 1)
                return response, metadata

        factory, run_id = self._blocked_missing_item_run(
            BrokenSecondReview(), "Toolbar work.\n\n" + FIFTEEN_ITEMS
        )
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")

        first, second = factory.store.review_notes_report(run_id)
        self.assertFalse(second["available"])
        changes = first["next_reviewed_attempt"]
        self.assertFalse(changes["findings_compared"])
        for key in ("findings_repeated", "findings_no_longer_reported", "findings_new"):
            self.assertNotIn(key, changes)

    def test_review_notes_do_not_match_neighbouring_or_anchorless_gaps(self):
        issue = {"title": "Synthetic", "body": "Keep rule alpha. Keep rule beta."}
        gap = lambda quote: {
            "gap_kind": "missing_behavior",
            "quote": quote,
            "location": workflow._issue_quote_location(quote, issue, {}),
        }
        self.assertFalse(state_module._same_gap(gap("Keep rule alpha."), gap("Keep rule beta.")))
        self.assertTrue(state_module._same_gap(gap("Keep rule alpha."), gap("rule alpha.")))
        anchorless = {"gap_kind": "missing_behavior", "quote": None, "location": None}
        self.assertFalse(state_module._same_gap(anchorless, dict(anchorless)))

    def test_review_notes_locate_quotes_only_in_the_text_the_reviewer_was_given(self):
        tail = "Acceptance: keep the final checkout confirmation visible."
        agents = QuotingReviewAgents(("UNSELECTED_MIDDLE_MARKER", tail, "SELECTED_HEAD_MARKER"))
        prepared = self._adopt_long_issue_with_selected_input(agents)
        factory, run_id = prepared["factory"], prepared["run_id"]
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        findings = factory.store.review_notes_report(run_id)[0]["findings"]
        self.assertEqual(
            [item["quote_status"] for item in findings], ["not_found", "verified", "verified"]
        )
        body = prepared["body"]
        self.assertEqual(findings[1]["location"]["char_start"], prepared["tail_start"])
        self.assertEqual(
            findings[1]["location"]["line_start"], body.count("\n", 0, prepared["tail_start"]) + 1
        )

    def test_private_text_guard_covers_the_candidate_kept_in_review_notes(self):
        agents = QuotingReviewAgents(reason="other")
        factory = Factory(self.repo, agents, recipe())
        run_id = self._run_to_requirements(factory)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        rows = factory.store.review_notes_report(run_id)[0]["requirements"]
        state = factory.store.load(run_id)
        self.assertIsNone(state["stages"]["requirements"].get("artifact"))
        copied = "Synthetic copy: " + rows[0]["text"]
        self.assertGreaterEqual(len(rows[0]["text"]), 40)
        self.assertTrue(improvements._copies_private_text(factory.store, state, [copied]))

    def test_a_block_naming_more_ids_than_are_kept_keeps_its_findings(self):
        factory = Factory(self.repo, ManyFeedbackAgents(), recipe())
        run_id = self._run_to_requirements(factory)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        entry = factory.store.load(run_id)["stages"]["requirements"]["history"][0]
        self.assertEqual(entry["reason_code"], "requirement_mismatch")
        self.assertEqual(entry["feedback_ids"], [f"REQ-{index:03d}" for index in range(1, 11)])
        # IDs past the kept ten are removed from the rows, and equal rows are kept once.
        self.assertEqual(
            [row["requirement_id"] for row in entry["requirement_repair"]["findings"]],
            ["REQ-001", None],
        )
        notes = factory.store.review_notes_report(run_id)[0]
        self.assertTrue(notes["available"])
        self.assertEqual(len(notes["findings"]), 3)

    def test_a_pass_naming_more_ids_than_are_kept_is_still_refused(self):
        factory = Factory(self.repo, ManyFeedbackAgents("PASS"), recipe())
        run_id = self._run_to_requirements(factory)
        with self.assertRaisesRegex(StateError, "failed"):
            factory.run_stage(run_id, "requirements")
        stage = factory.store.load(run_id)["stages"]["requirements"]
        self.assertEqual(stage["status"], "failed")

    def test_review_notes_keeps_japanese_spacing_and_neutralizes_controls(self):
        shown = cli._terminal_safe_value({"quote": "要件\u3000一覧\u00a0表\r\n次\u009b\u202e"})
        self.assertEqual(shown, {"quote": "要件\u3000一覧\u00a0表\n次??"})

    @stops_at_a_block
    def test_review_notes_output_and_status_pointers(self):
        class ControlAgents(FixtureAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "spec" and role == "reviewer":
                    response["evidence"] = ["Synthetic\u009b31m reason\u202e here."]
                return response, metadata

        agents = ControlAgents(block_once={"spec"})
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "spec")

        value, _text = self.cli_json(
            factory, "review-notes", "--repo", str(self.repo_root), "--run", run_id
        )
        self.assertEqual(value["attempts"][0]["reviewer_notes"], ["Synthetic?31m reason? here."])
        _status, status_text = self.cli_json(
            factory, "status", "--repo", str(self.repo_root), "--run", run_id
        )
        self.assertIn("factory review-notes", status_text)

    @stops_at_a_block
    def test_review_notes_keep_why_a_spec_attempt_was_blocked(self):
        agents = FixtureAgents(block_once={"spec"})
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "spec")

        [item] = factory.store.review_notes_report(run_id)
        self.assertEqual((item["stage"], item["attempt"], item["available"]), ("spec", 1, True))
        self.assertEqual(item["reviewer_notes"], ["The requirement artifact needs revision."])
        self.assertNotIn(
            "needs revision", json.dumps(factory.store.load(run_id), ensure_ascii=False)
        )

    @stops_at_a_block
    def test_review_notes_that_cannot_be_read_do_not_stop_a_retry(self):
        self.write_issue(body="Toolbar work.\n\n" + FIFTEEN_ITEMS)
        agents = MissingItemAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements")
        with closing(factory.store._connect(run_id)) as db:
            db.execute("UPDATE blocked_review_notes SET payload = '{}'")
            db.commit()

        report = factory.store.review_notes_report(run_id)
        self.assertEqual((report[0]["available"], report[0]["findings"]), (False, []))
        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        self.assertNotIn("previous_review", agents.requirement_worker_calls[1])

    @stops_at_a_block
    def test_unknown_requirement_or_evidence_anchor_keeps_independent_block_and_discards_findings(self):
        for bad_anchor in ("requirement", "evidence"):
            with self.subTest(bad_anchor=bad_anchor):
                agents = RequirementRepairAgents()
                if bad_anchor == "requirement":
                    agents.finding_requirement_id = "REQ-999"
                else:
                    agents.finding_evidence_id = "evc-" + "0" * 32
                factory = Factory(self.repo, agents, recipe())
                run_id = factory.new_run()
                factory.run_stage(run_id, "analyze")
                factory.run_stage(run_id, "graph")
                factory.bind_issue(run_id, "example/project#7", self.fixture)
                decision = self.triage_bound_issue(factory, run_id)
                self.assertEqual(decision["decision"], "adopt")

                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "requirements")

                saved = factory.store.load(run_id)
                review = saved["reviews"]["requirements"]
                entry = saved["stages"]["requirements"]["history"][0]
                self.assertEqual(review["verdict"], "BLOCK")
                self.assertEqual(review["reviewer_verdict"], "BLOCK")
                self.assertEqual(review["stop_source"], "reviewer_only")
                self.assertEqual(review["feedback_ids"], ["REQ-001"])
                self.assertEqual(entry["requirement_repair"]["findings"], [])
                context = factory.store.requirement_repair_context(run_id, entry)
                self.assertTrue(context["available"])
                self.assertEqual(context["findings"], [])

    def test_requirements_fail_closed_when_saved_selected_snapshot_is_missing_or_substituted(self):
        for mutation in ("missing", "body_text", "comment_id", "comment_text"):
            with self.subTest(mutation=mutation):
                prepared = self._adopt_long_issue_with_selected_input()
                intake_store = issue_intake.IssueIntakeStore(self.repo.state_dir)
                decision = prepared["decision"]
                if mutation == "missing":
                    with closing(sqlite3.connect(intake_store.path)) as db:
                        db.execute(
                            "DELETE FROM intake_snapshots WHERE run_id=? AND issue_sha256=? AND input_sha256=?",
                            (
                                prepared["run_id"],
                                decision["issue_sha256"],
                                decision["input_sha256"],
                            ),
                        )
                        db.commit()
                else:
                    self._replace_saved_intake_snapshot(prepared, mutation=mutation)

                calls_before = len(prepared["agents"].calls)
                with self.assertRaises((WorkflowError, StateError)):
                    prepared["factory"].run_stage(prepared["run_id"], "requirements")
                self.assertFalse(
                    any(
                        call["stage"] == "requirements" and call["role"] == "worker"
                        for call in prepared["agents"].calls[calls_before:]
                    )
                )

    def test_issue_binding_current_check_rejects_changed_context_with_same_identity(self):
        prepared = self._adopt_long_issue_with_selected_input()
        factory = prepared["factory"]
        expected = factory._approved_issue_binding(
            prepared["run_id"], prepared["state"]
        )
        changed = copy.deepcopy(expected)
        changed["issue_context"]["selected_comments"][0]["body"] = (
            "Different synthetic selected comment."
        )
        with patch.object(factory, "_approved_issue_binding", return_value=changed):
            with self.assertRaisesRegex(
                WorkflowError, "Issue intake decision changed before independent review"
            ):
                factory._assert_issue_binding_current(
                    prepared["run_id"],
                    prepared["state"],
                    expected,
                    phase="independent review",
                )

    def test_direct_issue_stage_reviews_require_run_issue_and_adopt_before_agent_calls(self):
        factory = Factory(self.repo, self.agent, recipe())
        run_id = factory.new_run()
        state = factory.store.load(run_id)
        for stage in ("requirements", "spec", "implement"):
            with self.subTest(stage=stage, missing="issue"):
                with self.assertRaisesRegex(WorkflowError, "issue must be bound"):
                    factory._review_once(stage, {}, state, run_id)
        self.assertEqual(self.agent.calls, [])

        factory.bind_issue(run_id, "example/project#7", self.fixture)
        state = factory.store.load(run_id)
        for stage in ("requirements", "spec", "implement"):
            with self.subTest(stage=stage, missing="adopt"):
                with self.assertRaisesRegex(WorkflowError, "Implementation is gated"):
                    factory._review_once(stage, {}, state, run_id)
            with self.subTest(stage=stage, missing="run_id"):
                with self.assertRaisesRegex(WorkflowError, "run identity is required"):
                    factory._review_once(stage, {}, state)
        with self.assertRaisesRegex(WorkflowError, "run identity is required"):
            factory._spec(state)
        self.assertEqual(self.agent.calls, [])

    def test_requirements_fail_closed_if_selected_snapshot_changes_during_attempt(self):
        class SwapSnapshotAgents(FixtureAgents):
            def __init__(inner_self, mutation_phase):
                super().__init__()
                inner_self.mutation_phase = mutation_phase
                inner_self.prepared = None

            def respond(inner_self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "requirements" and role == inner_self.mutation_phase:
                    self._replace_saved_intake_snapshot(
                        inner_self.prepared, mutation="body_text"
                    )
                return response, metadata

        for mutation_phase in ("worker", "reviewer"):
            with self.subTest(mutation_phase=mutation_phase):
                agents = SwapSnapshotAgents(mutation_phase)
                prepared = self._adopt_long_issue_with_selected_input(agents)
                agents.prepared = prepared
                calls_before = len(agents.calls)
                with self.assertRaises((WorkflowError, StateError)):
                    prepared["factory"].run_stage(prepared["run_id"], "requirements")
                attempt_calls = agents.calls[calls_before:]
                self.assertTrue(
                    any(
                        call["stage"] == "requirements" and call["role"] == "worker"
                        for call in attempt_calls
                    )
                )
                reviewer_called = any(
                    call["stage"] == "requirements" and call["role"] == "reviewer"
                    for call in attempt_calls
                )
                self.assertEqual(reviewer_called, mutation_phase == "reviewer")
                status = prepared["factory"].store.load(prepared["run_id"])
                self.assertNotEqual(status["stages"]["requirements"]["status"], "passed")
                self.assertNotEqual(
                    status["stages"]["requirements"]["history"][-1]["status"],
                    "passed",
                )

    def run_through_implementation(self, run_id):
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(self.factory, run_id)
        for stage in ("requirements", "spec", "implement"):
            self.factory.run_stage(run_id, stage)

    def run_through_preview(self, run_id):
        self.run_through_implementation(run_id)
        self.factory.run_stage(run_id, "preview")

    def _runtime_record(self, stage, role, *, outcome="completed"):
        return runtime_profile.make_call_record(
            stage=stage,
            role=role,
            requested_timeout_seconds=180,
            effective_timeout_seconds=180,
            elapsed_ms=25,
            outcome=outcome,
        )

    def test_runtime_records_are_persisted_per_attempt_without_retry_bleed(self):
        class TimeoutOnceAgents(FixtureAgents):
            failed_once = False

            def respond(inner_self, stage, role, instructions, data, schema):
                if stage == "requirements" and role == "worker" and not inner_self.failed_once:
                    inner_self.failed_once = True
                    error = AgentTimeoutError("bounded request timed out")
                    error.runtime_record = self._runtime_record(
                        stage, role, outcome="timed_out"
                    )
                    raise error
                response, metadata = super(TimeoutOnceAgents, inner_self).respond(
                    stage, role, instructions, data, schema
                )
                metadata["runtime_record"] = self._runtime_record(stage, role)
                return response, metadata

        agents = TimeoutOnceAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        history = factory.store.load(run_id)["stages"]["requirements"]["history"]
        self.assertEqual([entry["status"] for entry in history], ["failed", "passed"])
        self.assertEqual([item["observed"]["outcome"] for item in history[0]["runtime"]], ["timed_out"])
        self.assertEqual(
            [item["role"] for item in history[1]["runtime"]], ["worker", "reviewer"]
        )
        status = factory.status(run_id)
        self.assertEqual(status["stages"]["requirements"]["history"][0]["failure_class"], "model_timeout")
        self.assertEqual(
            [entry["attempt"] for entry in history],
            [1, 2],
        )
        self.assertEqual(len(status["stages"]["requirements"]["history"][1]["runtime"]), 2)

    def test_auto_retry_requires_fresh_same_stage_attempt_receipt(self):
        run_id = self.factory.new_run()

        def timeout(_state):
            raise AgentTimeoutError("synthetic prior timeout")

        with self.assertRaises(StateError):
            self.factory.store.run_stage(
                run_id,
                "analyze",
                timeout,
                lambda _artifact, _state: {},
            )

        seeded = self.factory.store.load(run_id)
        self.assertEqual(seeded["stages"]["analyze"]["attempts"], 1)
        self.assertEqual(
            seeded["stages"]["analyze"]["history"][0]["failure_class"],
            "model_timeout",
        )

        original_run_stage = self.factory.store.run_stage
        store_calls = []

        def stop_if_retried(*args, **kwargs):
            store_calls.append((args, kwargs))
            if len(store_calls) > 1:
                raise AssertionError("unrelated pre-attempt error triggered a stale auto-retry")
            return original_run_stage(*args, **kwargs)

        events = []
        with patch.object(self.factory.store, "run_stage", new=stop_if_retried):
            with self.assertRaisesRegex(StateError, "retry_reason must use a fixed operator reason code"):
                self.factory.run_stage(
                    run_id,
                    "analyze",
                    retry_reason="not-a-fixed-code",
                    event_sink=events.append,
                )

        self.assertEqual(len(store_calls), 1)
        self.assertEqual(events, [])
        after = self.factory.store.load(run_id)
        self.assertEqual(after, seeded)

    def test_auto_retry_does_not_reuse_timeout_receipt_after_pre_attempt_error(self):
        class TimeoutRequirementsWorker(FixtureAgents):
            def __init__(inner_self):
                super().__init__()
                inner_self.worker_timeouts = 0

            def respond(inner_self, stage, role, instructions, data, schema):
                if stage == "requirements" and role == "worker":
                    inner_self.worker_timeouts += 1
                    raise AgentTimeoutError("synthetic first-attempt timeout")
                return super(TimeoutRequirementsWorker, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agents = TimeoutRequirementsWorker()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)

        original_run_stage = factory.store.run_stage
        store_calls = []

        def invalidate_only_the_auto_retry(*args, **kwargs):
            store_calls.append((args, kwargs))
            if len(store_calls) == 1:
                return original_run_stage(*args, **kwargs)
            if len(store_calls) == 2:
                kwargs["retry_reason"] = "not-a-fixed-code"
                return original_run_stage(*args, **kwargs)
            raise AssertionError("pre-attempt StateError reused a stale timeout receipt")

        events = []
        with patch.object(factory.store, "run_stage", new=invalidate_only_the_auto_retry):
            with self.assertRaisesRegex(
                StateError, "retry_reason must use a fixed operator reason code"
            ):
                factory.run_stage(run_id, "requirements", event_sink=events.append)

        self.assertEqual(len(store_calls), 2)
        self.assertEqual(agents.worker_timeouts, 1)
        stage = factory.store.load(run_id)["stages"]["requirements"]
        self.assertEqual(stage["attempts"], 1)
        self.assertEqual(len(stage["history"]), 1)
        self.assertEqual(stage["history"][0]["failure_class"], "model_timeout")
        self.assertEqual(
            [(event["attempt"], event["state"]) for event in events],
            [(1, "started"), (1, "failed")],
        )

    def test_auto_retry_stops_after_maximum_fresh_timeout_attempts(self):
        class TimeoutEveryRequirementsWorker(FixtureAgents):
            def __init__(inner_self):
                super().__init__()
                inner_self.worker_timeouts = 0

            def respond(inner_self, stage, role, instructions, data, schema):
                if stage == "requirements" and role == "worker":
                    inner_self.worker_timeouts += 1
                    raise AgentTimeoutError("synthetic repeated timeout")
                return super(TimeoutEveryRequirementsWorker, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agents = TimeoutEveryRequirementsWorker()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        events = []

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements", event_sink=events.append)

        stage = factory.store.load(run_id)["stages"]["requirements"]
        self.assertEqual(workflow.MAX_STAGE_ATTEMPTS, 3)
        self.assertEqual(stage["attempts"], workflow.MAX_STAGE_ATTEMPTS)
        self.assertEqual(len(stage["history"]), workflow.MAX_STAGE_ATTEMPTS)
        self.assertEqual(
            [entry["attempt"] for entry in stage["history"]],
            [1, 2, 3],
        )
        self.assertTrue(
            all(
                entry["status"] == "failed"
                and entry["failure_class"] == "model_timeout"
                for entry in stage["history"]
            )
        )
        self.assertEqual(agents.worker_timeouts, workflow.MAX_STAGE_ATTEMPTS)
        self.assertEqual(
            [(event["attempt"], event["state"]) for event in events],
            [(1, "started"), (1, "failed"), (2, "started"), (2, "failed"), (3, "started"), (3, "failed")],
        )

    def test_auto_retry_does_not_retry_blocked_review(self):
        blocked = {
            "verdict": "BLOCK",
            "evidence": ["The synthetic graph review retains a known concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        factory, agents, run_id = self._synthetic_graph_run([blocked])
        events = []

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph", event_sink=events.append)

        stage = factory.store.load(run_id)["stages"]["graph"]
        reviewer_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(stage["status"], "blocked")
        self.assertEqual(stage["attempts"], 1)
        self.assertEqual(len(stage["history"]), 1)
        self.assertEqual(len(reviewer_calls), 1)
        self.assertEqual(
            [(event["attempt"], event["state"]) for event in events],
            [(1, "started"), (1, "blocked")],
        )

    def test_auto_retry_finalization_race_does_not_allocate_losing_attempt(self):
        class TimeoutRequirementsWorker(FixtureAgents):
            def __init__(inner_self):
                super().__init__()
                inner_self.worker_timeouts = 0

            def respond(inner_self, stage, role, instructions, data, schema):
                if stage == "requirements" and role == "worker":
                    inner_self.worker_timeouts += 1
                    raise AgentTimeoutError("synthetic outer-attempt timeout")
                return super(TimeoutRequirementsWorker, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agents = TimeoutRequirementsWorker()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        competitor_store = state_module.Store(factory.store.state_dir)
        lock_path = factory.store.run_dir(run_id) / "stage.lock"
        events = []
        lock_enters = 0
        competitor_completed = False
        competitor_state = None

        def competitor_timeout(_state):
            raise AgentTimeoutError("synthetic competing attempt timeout")

        original_enter = state_module._RunFileLock.__enter__

        def interleave_before_outer_retry(lock):
            nonlocal lock_enters, competitor_completed, competitor_state
            if lock.path == lock_path:
                lock_enters += 1
                if lock_enters == 2:
                    competitor_completed = True
                    with self.assertRaises(StateError):
                        competitor_store.run_stage(
                            run_id,
                            "requirements",
                            competitor_timeout,
                            lambda _artifact, _state: {},
                        )
                    competitor_state = competitor_store.load(run_id)
                    competing = competitor_state["stages"]["requirements"]
                    self.assertEqual(competing["attempts"], 2)
                    self.assertEqual(competing["history"][-1]["failure_class"], "model_timeout")
            return original_enter(lock)

        with patch.object(
            state_module._RunFileLock,
            "__enter__",
            new=interleave_before_outer_retry,
        ):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "requirements", event_sink=events.append)

        self.assertTrue(competitor_completed)
        self.assertEqual(agents.worker_timeouts, 1)
        self.assertEqual(lock_enters, 3)  # First caller, outer retry, nested competitor.
        self.assertEqual(
            [(event["attempt"], event["state"]) for event in events],
            [(1, "started"), (1, "failed")],
        )
        final_state = factory.store.load(run_id)
        self.assertEqual(final_state, competitor_state)
        stage = final_state["stages"]["requirements"]
        self.assertEqual(stage["attempts"], 2)
        self.assertEqual(len(stage["history"]), 2)
        self.assertEqual(
            [entry["attempt"] for entry in stage["history"]],
            [1, 2],
        )
        self.assertEqual(
            [entry["failure_class"] for entry in stage["history"]],
            ["model_timeout", "model_timeout"],
        )

    def test_tampered_approved_preview_fails_keyed_auth_before_docker(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
        state = self.factory.store.load(run_id)
        preview_record = state["stages"]["preview"]
        preview_artifact = preview_record["artifact"]
        preview_artifact["commit"] = "0" * 40
        digest = state_module._digest(preview_artifact)
        stable_digest = state_module._stable_artifact_digest(preview_artifact)
        preview_record["artifact_sha256"] = digest
        preview_record["history"][-1]["artifact_sha256"] = digest
        preview_record["history"][-1]["artifact_stable_sha256"] = stable_digest
        with closing(self.factory.store._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.factory.store._write_state(db, state)
            db.commit()
        self.factory.store.load(run_id)
        with patch("factory.workflow._PreviewStartupBoundary") as deployment:
            with self.assertRaisesRegex(StateError, "Preview authorization failed"):
                self.factory.run_stage(run_id, "verify")
        deployment.assert_not_called()

    def test_blocked_candidate_is_not_reviewed_again_when_only_check_durations_differ(self):
        for stage in ("preview", "verify"):
            for legacy in (False, True):
                with self.subTest(stage=stage, legacy=legacy):
                    agents = FixtureAgents()
                    factory = self.factory = Factory(self.repo, agents, recipe())
                    run_id = factory.new_run()
                    seconds = iter(range(1, 1_000))
                    original = getattr(factory, f"_{stage}")

                    def produce(*arguments, **options):
                        artifact = original(*arguments, **options)
                        # Real checks never take exactly the same time twice.
                        artifact["timing"] = [{"duration_seconds": next(seconds)}]
                        return artifact

                    keys = state_module._LEGACY_VOLATILE_ARTIFACT_KEYS if legacy else None
                    digest = state_module._stable_artifact_digest
                    with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
                        with patch.object(factory, f"_{stage}", produce):
                            agents.block_once.add(stage)
                            with patch.object(
                                state_module,
                                "_stable_artifact_digest",
                                (lambda value, *_a: digest(value, keys)) if legacy else digest,
                            ):
                                with self.assertRaisesRegex(StateError, "blocked by review"):
                                    self.run_through_preview(run_id)
                                    factory.run_stage(run_id, "verify")
                            if legacy:
                                # The old digest includes the time, so only an equal time can match it.
                                seconds = iter([1])
                            with self.assertRaises(state_module.BlockedArtifactReplayError):
                                factory.run_stage(run_id, stage, retry_reason="independent_evidence_added")

    SUMMARY_LABEL = (
        "The implementation worker wrote the text below during the implement stage, before the preview and "
        "verification stages ran. The recorded check results are in the Verification section."
    )

    def run_to_verify(self, summary, agents=None):
        agents = agents or FixtureAgents()
        original = agents.respond

        def respond(stage, role, *arguments):
            response, metadata = original(stage, role, *arguments)
            if (stage, role) == ("implement", "worker"):
                response["summary"] = summary
            return response, metadata

        agents.respond = respond
        self.factory = Factory(self.repo, agents, recipe())
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
            self.factory.run_stage(run_id, "verify")
        return agents, run_id

    def test_lean_consideration_record_is_not_given_to_candidate_reviews(self):
        record = {
            "decision": "formalize",
            "property": "The heading never becomes empty.",
            "rationale": "Recorded while the specification was written.",
            "scope": "The checkout heading.",
        }
        agents = FixtureAgents()
        original = agents.respond

        def respond(stage, role, *arguments):
            response, metadata = original(stage, role, *arguments)
            if (stage, role) == ("spec", "worker"):
                response["lean"] = dict(record)
            return response, metadata

        agents.respond = respond
        agents, run_id = self.run_to_verify("Changed the heading.", agents)
        self.factory.run_stage(run_id, "report")

        [spec_review] = self._requests(agents, "spec", "reviewer")
        self.assertEqual(spec_review["data"]["artifact"]["lean"], record)
        [worker] = self._requests(agents, "implement", "worker")
        self.assertNotIn(record["property"], json.dumps(worker["data"]))
        for stage in ("implement", "verify"):
            with self.subTest(stage=stage):
                [review] = self._requests(agents, stage, "reviewer")
                specification = review["data"]["prerequisites"]["approved_specification"]
                self.assertEqual(specification["criteria"][0]["id"], "AC-001")
                self.assertNotIn("lean", specification)
                self.assertNotIn(record["property"], json.dumps(review["data"]))
        [report_review] = self._requests(agents, "report", "reviewer")
        self.assertEqual(report_review["data"]["prerequisites"]["approved_specification"]["lean"], record)

    def test_report_dates_the_worker_summary_and_keeps_its_text(self):
        # The false claim is for the reviewer to judge: it stays visible next to the results.
        for summary in ("Changed the heading. The checks were not run.", "All 99 checks passed, also no-such-check."):
            with self.subTest(summary=summary):
                agents, run_id = self.run_to_verify(summary)
                self.factory.run_stage(run_id, "report")
                markdown = self.factory.store.get_artifact(run_id, "report")["markdown"]
                self.assertIn(
                    f"## Change summary\n\n{self.SUMMARY_LABEL}\n\n{summary}\n\n## Acceptance criteria\n", markdown
                )
                self.assertIn("\n## Verification\n", markdown)
                review = next(
                    call for call in agents.calls if (call["stage"], call["role"]) == ("report", "reviewer")
                )
                self.assertEqual(review["data"]["artifact"]["markdown"], markdown)
                self.assertTrue(review["data"]["prerequisites"]["verified_checks"])

    def test_issue226_report_marks_unverified_statements_without_their_text(self):
        self.write_issue(body=f"Please change the checkout heading.\n{_SCOPE_LINE}")
        agents, run_id = self.run_to_verify("Changed the heading.", UnverifiedStatementAgents())
        [preview_review] = self._requests(agents, "preview", "reviewer")
        listed = preview_review["data"]["prerequisites"]["unverified_statements"]
        self.assertEqual([item["issue_quote"] for item in listed], [_SCOPE_LINE])
        self.assertIn("Do not BLOCK because a listed passage", preview_review["instructions"])
        self.factory.run_stage(run_id, "report")
        markdown = self.factory.store.get_artifact(run_id, "report")["markdown"]
        self.assertIn("## Unverified statements (未確認)", markdown)
        self.assertIn("| UNV-001 | reading_scope | issue_body 2-2 | 未確認 (unverified) |", markdown)
        self.assertNotIn(_SCOPE_LINE, markdown)

    def test_issue206_the_option_only_adds_to_the_review_requests_of_three_stages(self):
        plain, plain_run = self.run_to_verify("Changed the heading.")
        plain_status = cli._safe_status(self.factory.status(plain_run))
        self.factory.run_stage(plain_run, "report")
        plain_report = self.factory.store.get_artifact(plain_run, "report")["markdown"]
        self.assertNotIn("review_advisories", plain_status)
        self.assertNotIn("review_advisories", self.factory.store.load(plain_run))
        self.assertNotIn("## Review advisories", plain_report)
        self.assertIsNone(self.factory.store.review_advisories_report(plain_run))

        original = Factory.new_run
        with patch.object(Factory, "new_run", lambda factory: original(factory, review_advisories=True)):
            chosen, _run_id = self.run_to_verify("Changed the heading.", AdvisoryAgents())

        def requests(agents):
            return [(call["stage"], call["role"], call["instructions"], call["schema"]) for call in agents.calls]

        stripped = []
        for stage, role, instructions, schema in requests(chosen):
            if "advisories" in schema["properties"]:
                self.assertEqual(role, "reviewer")
                self.assertIn(stage, ("requirements", "spec", "implement"))
                self.assertIn("List every blocking shortfall in evidence", instructions)
                instructions = instructions.replace(workflow._ADVISORY_REPORT_INSTRUCTIONS[stage], "").replace(
                    "every blocking shortfall you can find", "every shortfall you can find"
                )
                properties = {key: value for key, value in schema["properties"].items() if key != "advisories"}
                schema = {**schema, "properties": properties,
                          "required": [key for key in schema["required"] if key != "advisories"]}
            stripped.append((stage, role, instructions, schema))
        self.assertEqual(
            json.dumps(stripped, sort_keys=True), json.dumps(requests(plain)[:len(stripped)], sort_keys=True)
        )

    def test_issue206_advisories_are_counted_in_the_report_and_never_sent_again(self):
        agents = AdvisoryAgents()
        original = Factory.new_run
        with patch.object(Factory, "new_run", lambda factory: original(factory, review_advisories=True)):
            agents, run_id = self.run_to_verify("Changed the heading.", agents)
        self.factory.run_stage(run_id, "report")

        asked = [
            call["stage"] for call in agents.calls
            if call["role"] == "reviewer" and "advisories" in call["schema"]["properties"]
        ]
        self.assertEqual(asked, ["requirements", "spec", "implement"])
        sent = json.dumps([[call["instructions"], call["data"]] for call in agents.calls], default=str)
        self.assertNotIn("ADVISORY_CANARY_206", sent)
        markdown = self.factory.store.get_artifact(run_id, "report")["markdown"]
        self.assertIn(
            "## Review advisories\n\n| Stage | Advisories |\n|---|---:|\n"
            "| requirements | 1 |\n| spec | 1 |\n| implement | 1 |\n", markdown,
        )
        shown = cli._safe_status(self.factory.status(run_id))
        self.assertEqual(shown["review_advisories"], {"requirements": 1, "spec": 1, "implement": 1})
        for value in (markdown, self.factory.store.load(run_id), shown):
            self.assertNotIn("ADVISORY_CANARY_206", json.dumps(value, default=str))

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["review-notes", "--repo", str(self.repo.root), "--run", run_id]), 0)
        listed = json.loads(output.getvalue())["advisories"]
        self.assertEqual(
            [(item["stage"], item["status"], item["advisories"]) for item in listed],
            [(stage, "passed", [_advisory(stage)]) for stage in ("requirements", "spec", "implement")],
        )
        self.assertTrue(improvements._copies_private_text(
            self.factory.store, self.factory.store.load(run_id), [_advisory("spec")["text"]]
        ))

    def test_report_blocked_before_the_summary_was_dated_can_be_reviewed_again(self):
        agents, run_id = self.run_to_verify("Changed the heading. The checks were not run.")
        current = self.factory._report_markdown

        def old_markdown(*arguments):
            text = current(*arguments)
            self.assertEqual(text.count(self.SUMMARY_LABEL + "\n\n"), 1)
            return text.replace(self.SUMMARY_LABEL + "\n\n", "")

        agents.block_once.add("report")
        with patch.object(self.factory, "_report_markdown", old_markdown):
            with self.assertRaisesRegex(StateError, "blocked by review"):
                self.factory.run_stage(run_id, "report")
            # Without the label nothing changed, so the run was stuck here.
            with self.assertRaises(state_module.BlockedArtifactReplayError):
                self.factory.run_stage(run_id, "report", retry_reason="review_feedback_applied")
        self.factory.run_stage(run_id, "report", retry_reason="review_feedback_applied")
        self.assertEqual(
            [item["status"] for item in self.factory.store.load(run_id)["stages"]["report"]["history"]],
            ["blocked", "failed", "passed"],
        )

    def _blocked_report(self):
        class ReportBlockAgents(FixtureAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if (stage, role) == ("report", "reviewer"):
                    response.update(
                        verdict="BLOCK", evidence=["The review-heading result cannot be confirmed."],
                        reason_code="insufficient_context", feedback_ids=["review-heading"],
                    )
                return response, metadata

        agents, run_id = self.run_to_verify("Changed the heading.", ReportBlockAgents())
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.factory.run_stage(run_id, "report")
        return agents, run_id

    def test_issue236_report_reviewer_is_told_what_the_host_generated_and_withheld(self):
        agents, run_id = self.run_to_verify("Changed the heading.")
        self.factory.run_stage(run_id, "report")
        [review] = self._requests(agents, "report", "reviewer")
        for text in (
            "the host generated artifact.markdown from this run's recorded state",
            "Check output, source file contents and diffs are intentionally not given",
            "is not insufficient_context",
            "implementation worker's own text",
            "BLOCK with report_mismatch",
            "PASS is not automatic",
            "missing only because the host cut a long value is not an omission",
        ):
            self.assertIn(text, review["instructions"])
        self.assertEqual(
            review["data"]["host_checks"], [{"id": "report_is_local_and_bounded", "passed": True}]
        )

    def test_issue236_report_reviewer_can_compare_the_regression_results(self):
        agents, run_id = self.run_to_verify("Changed the heading.")
        self.factory.run_stage(run_id, "report")
        [review] = self._requests(agents, "report", "reviewer")
        recorded = self.factory.store.get_artifact(run_id, "verify")["regression_evidence"]["results"]
        shown = review["data"]["prerequisites"]["regression_results"]
        self.assertTrue(shown)
        markdown = review["data"]["artifact"]["markdown"]
        for item, row in zip(shown, recorded, strict=True):
            self.assertLessEqual(set(item), set(workflow._MODEL_CHECK_FIELDS))
            self.assertIn(
                f"| {row['id']} | PASS | {row['exit_code']} | {row['duration_seconds']} |", markdown
            )
            for key in ("id", "passed", "exit_code", "duration_seconds"):
                self.assertEqual(item[key], row[key])

    def _report_notes_pointer(self, run_id):
        return f'`factory review-notes --repo "<REPO>" --run "{run_id}"`'

    @stops_at_a_block
    def test_issue236_blocked_report_cannot_be_rerun_and_status_says_so(self):
        agents, run_id = self._blocked_report()
        before = self.factory.store.load(run_id)
        calls = len(agents.calls)

        def next_action():
            status, _text = self.cli_json(
                self.factory, "status", "--repo", str(self.repo_root), "--run", run_id
            )
            return status["status"]["stop_gate"]["next_action"]

        self.assertIn("Do not rerun it", next_action())
        self.assertNotIn("failed_check_ids", next_action())
        self.assertEqual(next_action().count(self._report_notes_pointer(run_id)), 1)
        for reason in ("review_feedback_applied", "independent_evidence_added"):
            with self.assertRaises(state_module.BlockedArtifactReplayError):
                self.factory.run_stage(run_id, "report", retry_reason=reason)
            self.assertEqual(len(agents.calls), calls)
            # Kept after the replay refusal, and once the attempt limit is reached.
            if reason == "review_feedback_applied":
                self.assertIn("Do not rerun it", next_action())
            self.assertEqual(next_action().count(self._report_notes_pointer(run_id)), 1)
        [item] = self.factory.store.review_notes_report(run_id)
        self.assertEqual(
            (item["stage"], item["reviewer_notes"]), ("report", ["The review-heading result cannot be confirmed."])
        )
        state = self.factory.store.load(run_id)
        self.assertEqual(
            [item["status"] for item in state["stages"]["report"]["history"]], ["blocked", "failed", "failed"]
        )
        for stage in ("implement", "preview", "verify"):
            self.assertEqual(state["stages"][stage], before["stages"][stage])
        self.assertFalse((self.factory.store.run_dir(run_id) / "report.md").exists())

    @stops_at_a_block
    def test_issue236_report_guidance_stands_after_a_later_failed_attempt(self):
        agents, run_id = self._blocked_report()
        with self.assertRaises(StateError):
            Factory(self.repo, agents, None).run_stage(run_id, "report", retry_reason="review_feedback_applied")
        latest = self.factory.store.load(run_id)["stages"]["report"]["history"][-1]
        self.assertEqual(latest["status"], "failed")
        self.assertNotEqual(latest.get("failure_class"), "blocked_artifact_replay")
        action = self._safe_status(self.factory, run_id)["stop_gate"]["next_action"]
        self.assertIn("Do not rerun it", action)
        self.assertEqual(action.count(self._report_notes_pointer(run_id)), 1)

    @stops_at_a_block
    def test_issue236_report_guidance_stands_after_a_later_interrupt(self):
        _agents, run_id = self._blocked_report()
        with patch.object(self.factory, "_report_markdown", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.factory.run_stage(run_id, "report", retry_reason="review_feedback_applied")
        gate = self._safe_status(self.factory, run_id)["stop_gate"]
        self.assertEqual(gate["status"], "interrupted")
        self.assertIn("process has stopped", gate["next_action"])
        self.assertIn("Do not rerun it", gate["next_action"])
        self.assertIn(self._report_notes_pointer(run_id), gate["next_action"])

    @stops_at_a_block
    def test_issue236_report_guidance_stands_after_a_lost_stage_owner(self):
        _agents, run_id = self._blocked_report()
        current = self.factory._report_markdown
        observed = {}

        def markdown(*arguments):
            record = self.factory.store.load(run_id)["stages"]["report"]
            observed["live"] = self._safe_status(self.factory, run_id)["stop_gate"]
            expired = record["active_lease"]["expires_at_ms"] / 1_000 + 1
            with patch("factory.workflow.time.time", return_value=expired):
                observed["expired"] = self._safe_status(self.factory, run_id)["stop_gate"]
            return current(*arguments)

        with patch.object(self.factory, "_report_markdown", markdown):
            with self.assertRaises(state_module.BlockedArtifactReplayError):
                self.factory.run_stage(run_id, "report", retry_reason="review_feedback_applied")
        self.assertNotIn("Do not rerun it", observed["live"].get("next_action", ""))
        self.assertEqual(observed["expired"]["reason"], "stage_lease_expired")
        self.assertIn("process has stopped", observed["expired"]["next_action"])
        self.assertIn("Do not rerun it", observed["expired"]["next_action"])
        self.assertNotIn("review-notes", observed["live"].get("next_action", ""))
        self.assertIn(self._report_notes_pointer(run_id), observed["expired"]["next_action"])

    @stops_at_a_block
    def test_issue236_report_blocked_by_a_host_check_points_to_the_failed_checks(self):
        _agents, run_id = self.run_to_verify("Changed the heading.")
        current = self.factory._stage_checks

        def checks(*arguments):
            return [{**item, "passed": False} for item in current(*arguments)]

        with patch.object(self.factory, "_stage_checks", checks):
            with self.assertRaisesRegex(StateError, "blocked by review"):
                self.factory.run_stage(run_id, "report")
        action = self._safe_status(self.factory, run_id)["stop_gate"]["next_action"]
        self.assertIn("Do not rerun it", action)
        self.assertIn("failed_check_ids", action)
        # The reviewer passed, so there is no reviewer text to point at.
        self.assertNotIn("review-notes", action)
        [item] = self.factory.store.review_notes_report(run_id)
        self.assertEqual((item["available"], item["stop_source"]), (False, "deterministic_only"))

    def test_passed_report_saved_without_the_dated_summary_stays_valid(self):
        _agents, run_id = self.run_to_verify("Changed the heading.")
        current = self.factory._report_markdown
        with patch.object(
            self.factory,
            "_report_markdown",
            lambda *arguments: current(*arguments).replace(self.SUMMARY_LABEL + "\n\n", ""),
        ):
            self.factory.run_stage(run_id, "report")
        reopened = Factory(self.repo, FixtureAgents(), recipe())
        self.assertNotIn(self.SUMMARY_LABEL, reopened.store.get_artifact(run_id, "report")["markdown"])
        self.assertEqual(reopened.status(run_id)["stages"]["report"]["status"], "passed")

    def test_run_saved_with_durations_in_its_stable_digests_stays_valid(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
            self.factory.run_stage(run_id, "verify")
            state = self.factory.store.load(run_id)
            record = state["stages"]["verify"]
            old = state_module._stable_artifact_digest(
                record["artifact"], state_module._LEGACY_VOLATILE_ARTIFACT_KEYS
            )
            self.assertNotEqual(old, record["history"][-1]["artifact_stable_sha256"])
            for value, valid in ((old, True), ("0" * 64, False)):
                record["history"][-1]["artifact_stable_sha256"] = value
                with closing(self.factory.store._connect(run_id)) as db:
                    self.factory.store._write_state(db, state)
                    db.commit()
                with self.subTest(valid=valid):
                    if valid:
                        self.factory.store.get_artifact(run_id, "verify")
                    else:
                        with self.assertRaisesRegex(StateError, "Stable artifact digest is invalid"):
                            self.factory.store.get_artifact(run_id, "verify")

    def test_missing_external_recipe_or_auth_key_stops_before_docker(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
        state = self.factory.store.load(run_id)
        no_recipe = Factory(self.repo, FixtureAgents(), None)
        with patch("factory.workflow._PreviewStartupBoundary") as deployment:
            with self.assertRaises(WorkflowError):
                no_recipe._verify(state)
        deployment.assert_not_called()

        missing_key = self.root / "missing-key-dir" / "runtime-auth.key"
        with patch("factory.runtime_auth.default_key_path", return_value=missing_key):
            with patch("factory.workflow._PreviewStartupBoundary") as deployment:
                with self.assertRaisesRegex(WorkflowError, "authorization key is missing"):
                    self.factory._verify(state)
            deployment.assert_not_called()

    def test_analyze_review_summary_reports_full_bounded_inventory_and_excerpt_omissions(self):
        analysis = analysis_artifact("a" * 40, omitted=4)
        summary = workflow._review_summary("analyze", analysis)
        self.assertEqual(summary["summary"]["tracked_entries"], 38)
        self.assertEqual(
            (summary["file_inventory"]["total"], summary["file_inventory"]["shown"],
             summary["file_inventory"]["omitted"], summary["file_inventory"]["truncated"]),
            (34, 34, 0, False),
        )
        self.assertEqual(len(summary["file_inventory"]["items"]), 34)
        self.assertEqual(
            (summary["file_details"]["total"], summary["file_details"]["shown"],
             summary["file_details"]["omitted"], summary["file_details"]["truncated"]),
            (34, 12, 22, True),
        )

    def test_legacy_requirements_artifact_without_optional_arrays_remains_readable(self):
        legacy = {
            "summary": "Legacy saved requirements.",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "Keep the saved requirement readable.",
                    "source": "issue",
                    "evidence_paths": [],
                }
            ],
            "open_questions": [],
        }
        summary = workflow._review_summary("requirements", legacy)

        self.assertEqual(summary["requirements"], legacy["requirements"])
        self.assertEqual(summary["assumptions"], [])
        self.assertEqual(summary["clarification_resolutions"], [])

    def test_graph_review_summary_closes_sample_edges_and_reaches_late_edges(self):
        nodes = [
            {
                "id": f"file:src/module_{index:02}.py",
                "kind": "file",
                "path": f"src/module_{index:02}.py",
                "blob": f"{index + 1:040x}",
                "size": 12,
            }
            for index in range(16)
        ]
        edges = []

        def edge(name, source, target):
            edges.append(
                {
                    "id": f"edge:{name}",
                    "kind": "imports",
                    "source": source,
                    "target": target,
                    "evidence": {
                        "revision": "a" * 40,
                        "path": source.removeprefix("file:"),
                        "line": 1,
                        "text": "private source text",
                        "provenance": {"classification": "INFERRED", "method": "python-import"},
                    },
                }
            )

        edge("first", nodes[0]["id"], nodes[15]["id"])
        for index in range(1, 11, 2):
            edge(f"pair-{index}", nodes[index]["id"], nodes[index + 1]["id"])
        for index in range(18):
            edge(f"skipped-{index}", nodes[11]["id"], nodes[12]["id"])
        edge("late", nodes[0]["id"], nodes[15]["id"])
        artifact = {
            "schema_version": workflow.sources.GRAPH_SCHEMA_VERSION,
            "revision": "a" * 40,
            "nodes": nodes,
            "edges": edges,
            "summary": {"node_count": len(nodes), "edge_count": len(edges), "omitted_edges": 0},
        }

        summary = workflow._review_summary("graph", artifact)
        self.assertEqual(summary["graph_schema_version"], workflow.sources.GRAPH_SCHEMA_VERSION)
        node_ids = {item["id"] for item in summary["nodes"]["items"]}
        self.assertIn("file:src/module_15.py", node_ids)
        self.assertIn("edge:late", {item["id"] for item in summary["edges"]["items"]})
        self.assertEqual(
            (summary["nodes"]["total"], summary["nodes"]["shown"], summary["nodes"]["omitted"]),
            (16, 12, 4),
        )
        self.assertEqual(
            (summary["edges"]["total"], summary["edges"]["shown"], summary["edges"]["omitted"]),
            (25, 7, 18),
        )
        for item in summary["edges"]["items"]:
            self.assertIn(item["source"], node_ids)
            self.assertIn(item["target"], node_ids)
            self.assertEqual(
                item["evidence"]["provenance"],
                {"classification": "INFERRED", "method": "python-import"},
            )
            self.assertNotIn("text", item["evidence"])
        self.assertNotIn("private source text", json.dumps(summary))

    def test_graph_review_validation_rejects_bad_counts_endpoints_and_evidence(self):
        analysis = analysis_artifact(
            self.repo.revision,
            paths=["pkg/first.py", "pkg/second.py"],
        )
        analysis["files"][0]["excerpt"] = "import pkg.second"
        analysis["files"][0]["size"] = len("import pkg.second")
        analysis["summary"]["included_text_bytes"] += len("import pkg.second") - len("source 0")
        analysis["summary"]["scanned_blob_bytes"] = analysis["summary"]["included_text_bytes"]
        graph = workflow.sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        self.assertTrue(graph["edges"])
        workflow._validate_graph_review_artifact(graph, analysis, self.repo.revision)

        bad_count = json.loads(json.dumps(graph))
        bad_count["summary"]["edge_count"] += 1
        with self.assertRaisesRegex(WorkflowError, "counts"):
            workflow._validate_graph_review_artifact(bad_count, analysis, self.repo.revision)

        bad_revision = json.loads(json.dumps(graph))
        bad_revision["revision"] = "b" * 40
        with self.assertRaisesRegex(WorkflowError, "pinned revision"):
            workflow._validate_graph_review_artifact(bad_revision, analysis, self.repo.revision)

        bad_endpoint = json.loads(json.dumps(graph))
        bad_endpoint["edges"][0]["target"] = "file:pkg/missing.py"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_endpoint, analysis, self.repo.revision)

        bad_evidence = json.loads(json.dumps(graph))
        bad_evidence["edges"][0]["evidence"]["text"] = "changed evidence"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_evidence, analysis, self.repo.revision)

        bad_schema = json.loads(json.dumps(graph))
        bad_schema["schema_version"] = 1
        with self.assertRaisesRegex(WorkflowError, "pinned revision"):
            workflow._validate_graph_review_artifact(bad_schema, analysis, self.repo.revision)

        bad_provenance = json.loads(json.dumps(graph))
        bad_provenance["edges"][0]["evidence"]["provenance"]["classification"] = "EXTRACTED"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_provenance, analysis, self.repo.revision)

    def test_full_import_graph_fails_review_when_tampered_and_stays_out_of_model_data(self):
        (self.repo_root / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo_root / "app.py").write_text(
            "# " + "p" * 4_100 + "\nimport lib\n", encoding="utf-8"
        )
        self.git("add", "app.py", "lib.py")
        self.git("commit", "-m", "add a large importer")
        repo = Repository(self.repo_root)
        factory = Factory(repo, self.agent, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        state = factory.store.load(run_id)
        analysis = state["stages"]["analyze"]["artifact"]
        graph = state["stages"]["graph"]["artifact"]
        current = workflow.sources.GRAPH_FULL_IMPORT_SCHEMA_VERSION
        self.assertEqual(graph["schema_version"], current)
        workflow._validate_graph_review_artifact(graph, analysis, repo.revision)
        self.assertEqual(
            workflow._review_summary("graph", graph)["graph_schema_version"], current
        )

        tampered = copy.deepcopy(graph)
        tampered["edges"][0]["evidence"]["line"] = 1
        dropped = copy.deepcopy(graph)
        dropped["edges"] = []
        dropped["summary"]["edge_count"] = 0
        for bad in (tampered, dropped):
            with self.assertRaises(WorkflowError):
                workflow._validate_graph_review_artifact(bad, analysis, repo.revision)

        relabelled = {**graph, "schema_version": workflow.sources.GRAPH_SCHEMA_VERSION}
        with self.assertRaisesRegex(WorkflowError, "schema version"):
            workflow._validate_graph_review_artifact(relabelled, analysis, repo.revision)
        old_analysis = copy.deepcopy(analysis)
        for item in old_analysis["files"]:
            item.pop("python_imports", None)
        old_graph = workflow.sources.build_graph(old_analysis)
        old_graph["producer"] = graph["producer"]
        workflow._validate_graph_review_artifact(old_graph, old_analysis, repo.revision)
        with self.assertRaisesRegex(WorkflowError, "schema version"):
            workflow._validate_graph_review_artifact(
                {**old_graph, "schema_version": current}, old_analysis, repo.revision
            )

        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        for stage in ("requirements", "spec", "implement"):
            factory.run_stage(run_id, stage)
        self.assertIn("implement", {call["stage"] for call in self.agent.calls})
        self.assertNotIn("python_imports", json.dumps(
            [[call["instructions"], call["data"]] for call in self.agent.calls]
        ))

    def test_spec_worker_is_told_to_observe_every_behavior_a_requirement_states(self):
        run_id = self.factory.new_run()
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(self.factory, run_id)
        for stage in ("requirements", "spec"):
            self.factory.run_stage(run_id, stage)

        worker = next(call for call in self.agent.calls if (call["stage"], call["role"]) == ("spec", "worker"))
        self.assertIn(
            "must together observe every outcome and behavior its text states", worker["instructions"]
        )
        self.assertIn("using more criteria when needed", worker["instructions"])

    def test_graph_export_requires_approved_chain_and_preserves_digest_approved_legacy_shape(self):
        (self.repo_root / "app.py").write_text("import lib\n", encoding="utf-8")
        (self.repo_root / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git("add", "app.py", "lib.py")
        self.git("commit", "-m", "add graph fixture")
        factory = Factory(Repository(self.repo_root), FixtureAgents(), recipe())

        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        graph = factory.export_graph(run_id)
        self.assertEqual(graph["schema_version"], workflow.sources.GRAPH_SCHEMA_VERSION)
        self.assertEqual(graph["revision"], factory.repo.revision)
        self.assertTrue(graph["edges"])

        legacy_state = factory.store.load(run_id)
        legacy_graph = legacy_state["stages"]["graph"]["artifact"]
        legacy_graph.pop("schema_version")
        legacy_graph.pop("symbol_graph")
        legacy_graph["summary"] = {
            key: legacy_graph["summary"][key]
            for key in ("node_count", "edge_count", "omitted_edges")
        }
        for edge in legacy_graph["edges"]:
            edge["evidence"].pop("provenance")
        legacy_digest = state_module._digest(legacy_graph)
        legacy_stable_digest = state_module._stable_artifact_digest(legacy_graph)
        graph_record = legacy_state["stages"]["graph"]
        graph_record["artifact_sha256"] = legacy_digest
        graph_record["history"][-1]["artifact_sha256"] = legacy_digest
        graph_record["history"][-1]["artifact_stable_sha256"] = legacy_stable_digest
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                factory.store._write_state(db, legacy_state)

        legacy_graph = factory.export_graph(run_id)
        self.assertNotIn("schema_version", legacy_graph)
        self.assertTrue(
            all("provenance" not in edge["evidence"] for edge in legacy_graph["edges"])
        )

        bad_revision = dict(legacy_graph, revision="b" * 40)
        with patch.object(factory.store, "get_artifact", return_value=bad_revision):
            with self.assertRaisesRegex(WorkflowError, "pinned source revision"):
                factory.export_graph(run_id)

        tampered_state = factory.store.load(run_id)
        tampered_state["stages"]["graph"]["artifact"]["nodes"][0]["path"] = "../outside.py"
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                factory.store._write_state(db, tampered_state)
        with self.assertRaisesRegex(StateError, "Artifact digest"):
            factory.export_graph(run_id)

    def test_malformed_analysis_counts_fail_closed_before_reviewer_call(self):
        malformed = analysis_artifact(self.repo.revision, paths=["index.html", "README.md"])
        malformed["summary"]["included_files"] = 1
        run_id = self.factory.new_run()
        with patch("factory.workflow.sources.analyze", return_value=malformed):
            with self.assertRaisesRegex(StateError, "file counts"):
                self.factory.run_stage(run_id, "analyze")
        self.assertEqual(self.agent.calls, [])
        self.assertEqual(self.factory.store.load(run_id)["stages"]["analyze"]["status"], "failed")

    def test_ordinary_consumers_read_full_saved_revision_after_head_and_worktree_change(self):
        original = (
            "Pinned source beginning\n"
            + "段落の本文と説明です。\n" * 900
            + "PINNED_SOURCE_TAIL_726c1d\n"
        )
        self.assertGreater(len(original.encode("utf-8")), 4_000)
        (self.repo_root / "README.md").write_text(original, encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "pin long source fixture")

        pinned_repo = Repository(self.repo_root)
        pinned_revision = pinned_repo.revision
        initial_factory = Factory(pinned_repo, self.agent, recipe())
        run_id = initial_factory.new_run()
        initial_factory.run_stage(run_id, "analyze")
        initial_factory.run_stage(run_id, "graph")
        initial_factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(initial_factory, run_id)
        pinned_blob = self.git_text("rev-parse", f"{pinned_revision}:README.md")

        (self.repo_root / "README.md").write_text(
            "HEAD_ADVANCED_README_ONLY\n", encoding="utf-8"
        )
        self.git("add", "README.md")
        self.git("commit", "-m", "advance head after approved analysis")
        resumed_repo = Repository(self.repo_root)
        self.assertNotEqual(resumed_repo.revision, pinned_revision)
        (self.repo_root / "README.md").write_text(
            "WORKTREE_DIRTY_README_ONLY\n", encoding="utf-8"
        )
        resumed_factory = Factory(resumed_repo, self.agent, recipe())
        saved = resumed_factory.store.load(run_id)
        self.assertEqual(saved["revision"], pinned_revision)

        for stage in ("requirements", "spec", "implement"):
            resumed_factory.run_stage(run_id, stage)

        requirements_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        requirements_reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        implementation_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "implement" and call["role"] == "worker"
        )
        implementation_reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "implement" and call["role"] == "reviewer"
        )
        contexts = [
            requirements_worker["data"]["source_files"],
            requirements_reviewer["data"]["prerequisites"]["pinned_source_files"],
            implementation_worker["data"]["source_files"],
            implementation_reviewer["data"]["prerequisites"]["pinned_source_files"],
        ]
        self.assertTrue(all(context == contexts[0] for context in contexts[1:]))
        readme = next(item for item in contexts[0] if item["path"] == "README.md")
        self.assertEqual(readme["blob"], pinned_blob)
        self.assertEqual(readme["content"], original)
        self.assertEqual(readme["size"], len(original.encode("utf-8")))
        self.assertNotIn("excerpt", readme)
        for context in contexts:
            serialized = json.dumps(context, ensure_ascii=False)
            self.assertNotIn("HEAD_ADVANCED_README_ONLY", serialized)
            self.assertNotIn("WORKTREE_DIRTY_README_ONLY", serialized)
        for call in (
            requirements_worker,
            requirements_reviewer,
            implementation_worker,
            implementation_reviewer,
        ):
            self.assertIn("omission_reason", call["instructions"])
            self.assertIn("unseen", call["instructions"].casefold())

    def test_ordinary_context_byte_budget_omits_whole_files_and_fits_later_files(self):
        synthetic_root = self.root / "budget-repo"
        synthetic_root.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(synthetic_root), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )

        git("init", "--initial-branch=main")
        git("config", "user.email", "factory-tests@example.invalid")
        git("config", "user.name", "Factory Tests")
        original_files = {
            "00-budget-large-a.md": "界" * 75_000 + "\nLARGE_A_TAIL\n",
            "01-budget-large-b.md": "界" * 75_000 + "\nLARGE_B_TAIL\n",
        }
        original_files.update(
            {
                f"{index:02}-budget-small-{index}.md": "小さな資料の本文です。\n" * 80
                for index in range(2, 8)
            }
        )
        for path, content in original_files.items():
            (synthetic_root / path).write_text(content, encoding="utf-8")
        git("add", "--", *original_files)
        git("commit", "-m", "add context budget fixtures")

        repo = Repository(synthetic_root)
        analysis = workflow.sources.analyze(repo, repo.revision)
        context = workflow._source_context(
            repo,
            repo.revision,
            analysis,
            {"title": "Review budget documents"},
        )
        self.assertEqual([item["path"] for item in context], sorted(original_files))
        self.assertLessEqual(
            len(workflow._json_text(context).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        self.assertEqual(context[0]["content"], original_files[context[0]["path"]])
        omitted = context[1]
        self.assertIsNone(omitted["content"])
        self.assertEqual(
            omitted["omission_reason"], "serialized_source_context_byte_limit"
        )
        self.assertNotIn("excerpt", omitted)
        self.assertNotIn("界", json.dumps(omitted, ensure_ascii=False))
        for item in context[2:]:
            self.assertEqual(item["content"], original_files[item["path"]])
            self.assertNotIn("omission_reason", item)

    def test_scoped_model_payloads_omit_out_of_scope_source_text(self):
        marker = "OUTSIDE_SCOPE_SENTINEL_7e42a91f"
        (self.repo_root / "index.html").write_text(
            marker + "\n<h1>Checkout</h1>\n", encoding="utf-8"
        )
        self.git("add", "index.html")
        self.git("commit", "-m", "add distinct out-of-scope source marker")
        self.repo = Repository(self.repo_root)
        factory, _grant = self.scoped_factory(paths=("README.md",))
        run_id = factory.new_run()

        with patch("factory.workflow.tempfile.gettempdir", return_value=str(self.root)):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement", "preview", "verify", "report"):
                factory.run_stage(run_id, stage)

        for call in self.agent.calls:
            with self.subTest(stage=call["stage"], role=call["role"]):
                self.assertNotIn(marker, json.dumps(call, ensure_ascii=False))

        analyze_review = next(
            call for call in self.agent.calls
            if call["stage"] == "analyze" and call["role"] == "reviewer"
        )
        self.assertIn(
            "README.md",
            json.dumps(analyze_review["data"]["artifact"]["file_inventory"]),
        )
        self.assertEqual(
            [item["path"] for item in analyze_review["data"]["artifact"]["file_details"]["items"]],
            ["README.md"],
        )

        graph_review = next(
            call for call in self.agent.calls
            if call["stage"] == "graph" and call["role"] == "reviewer"
        )
        approved_analysis = graph_review["data"]["prerequisites"]["approved_analysis"]
        self.assertEqual(
            [item["path"] for item in approved_analysis["file_details"]["items"]],
            ["README.md"],
        )

        requirements_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        requirements_review = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        worker_context = requirements_worker["data"]["source_files"]
        reviewer_context = requirements_review["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(worker_context, reviewer_context)
        self.assertEqual([item["path"] for item in worker_context], ["README.md"])
        self.assertEqual(worker_context[0]["content"], "A checkout page fixture for the workflow.\n")

    @stops_at_a_block
    def test_path_mismatch_note_keeps_the_feedback_of_an_earlier_block(self):
        self.agent.block_once.add("requirements")
        run_id = self.factory.new_run()
        self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "graph")
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(self.factory, run_id)
        with self.assertRaises((StateError, WorkflowError)):
            self.factory.run_stage(run_id, "requirements")
        respond, feedback = self.agent.respond, []

        def cite_another_path(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if stage == "requirements" and role == "worker":
                feedback.append(data["prior_attempt_feedback"])
                if len(feedback) == 1:
                    response["requirements"][0]["evidence_paths"] = ["docs/not-supplied.md"]
                response["requirements"][0]["text"] = "Change the visible checkout page heading."
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=cite_another_path):
            with self.assertRaisesRegex((StateError, WorkflowError), "evidence"):
                self.factory.run_stage(run_id, "requirements", retry_reason="independent_evidence_added")
            self.factory.run_stage(run_id, "requirements", retry_reason="independent_evidence_added")
        after_block, after_mismatch = feedback
        request = [c for c in self.agent.calls if c["stage"] == "requirements" and c["role"] == "worker"][-1]
        self.assertIn("means that an earlier attempt was refused", request["instructions"])
        self.assertTrue(after_block)
        self.assertNotIn("failure_class", after_block)
        self.assertEqual(after_mismatch["failure_class"], "requirement_evidence_path_mismatch")
        self.assertGreater(len(after_mismatch), 1, after_mismatch)

    def test_scoped_requirements_support_approved_new_file_evidence(self):
        factory, _grant = self.scoped_factory(
            paths=("README.md", "docs/self-hosting.md")
        )
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)

        original_respond = self.agent.respond

        def cite_approved_new_path(stage, role, instructions, data, schema):
            response, metadata = original_respond(stage, role, instructions, data, schema)
            if stage == "requirements" and role == "worker":
                response["requirements"][0]["evidence_paths"] = ["docs/self-hosting.md"]
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=cite_approved_new_path):
            result = factory.run_stage(run_id, "requirements")

        self.assertEqual(
            result["requirements"][0]["evidence_paths"], ["docs/self-hosting.md"]
        )
        worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        worker_context = worker["data"]["source_files"]
        reviewer_context = reviewer["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(worker_context, reviewer_context)
        self.assertEqual(
            worker_context,
            [
                {
                    "path": "README.md",
                    "blob": self.git_text("rev-parse", "HEAD:README.md"),
                    "content": "A checkout page fixture for the workflow.\n",
                },
                {"path": "docs/self-hosting.md", "blob": None, "content": None},
            ],
        )

    def test_scoped_run_uses_one_exact_full_context_and_returns_read_only_receipt(self):
        factory, grant = self.scoped_factory()
        run_id = factory.new_run()
        created = factory.store.load(run_id)
        self.assertEqual(created["schema_version"], 2)
        self.assertEqual(created["self_host_scope"], grant.record())

        with (
            patch("factory.workflow.tempfile.gettempdir", return_value=str(self.root)),
            patch.object(
                workflow.branch,
                "scoped_source_context",
                wraps=workflow.branch.scoped_source_context,
            ) as scoped_context,
        ):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement", "preview", "verify"):
                factory.run_stage(run_id, stage)
            self.assertEqual(scoped_context.call_count, 1)

            implementation_worker = next(
                call
                for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "worker"
            )
            implementation_review = next(
                call
                for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "reviewer"
            )
            worker_context = implementation_worker["data"]["source_files"]
            reviewer_context = implementation_review["data"]["prerequisites"]["pinned_source_files"]
            self.assertEqual(worker_context, reviewer_context)
            self.assertEqual([item["path"] for item in worker_context], ["README.md"])
            self.assertEqual(
                worker_context[0]["content"],
                "A checkout page fixture for the workflow.\n",
            )
            self.assertRegex(worker_context[0]["blob"], r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
            self.assertNotIn("index.html", json.dumps(worker_context))
            self.assertNotIn("grant_path", json.dumps(implementation_worker["data"]))
            self.assertNotIn("argv", json.dumps(implementation_worker["data"]))
            scope_digest = workflow._canonical_digest(["README.md"])
            self.assertEqual(implementation_worker["data"]["scope_sha256"], scope_digest)
            self.assertEqual(
                implementation_review["data"]["prerequisites"]["scope_sha256"],
                scope_digest,
            )

            state = factory.store.load(run_id)
            for stage in ("implement", "preview", "verify"):
                self.assertEqual(state["stages"][stage]["status"], "passed")
            preview_artifact = state["stages"]["preview"]["artifact"]
            state_bytes_before = (factory.store.run_dir(run_id) / "state.sqlite3").read_bytes()
            refs_before = self.git_text("for-each-ref", "--format=%(refname):%(objectname)", "refs/heads/factory/")
            deployments_before = len(FakeDeployment.instances)
            receipt = factory.self_host_receipt(run_id)
            with patch.object(issue_intake, "review_unread", return_value=True), self.assertRaisesRegex(
                    StateError, "earlier Issue triage review"):
                factory.self_host_receipt(run_id)
            self.assertEqual(receipt["base_revision"], self.repo.revision)
            self.assertEqual(receipt["commit"], preview_artifact["commit"])
            self.assertEqual(receipt["tree"], preview_artifact["tree"])
            self.assertEqual(receipt["delta_sha256"], preview_artifact["scoped_delta_sha256"])
            self.assertEqual(receipt["image_id"], _IMAGE_ID)
            self.assertTrue(receipt["verify_checks"])
            self.assertTrue(all(item["passed"] for item in receipt["verify_checks"]))
            self.assertNotIn("README.md", json.dumps(receipt))
            self.assertNotIn("snapshot_path", receipt)
            self.assertEqual((factory.store.run_dir(run_id) / "state.sqlite3").read_bytes(), state_bytes_before)
            self.assertEqual(
                self.git_text("for-each-ref", "--format=%(refname):%(objectname)", "refs/heads/factory/"),
                refs_before,
            )
            self.assertEqual(len(FakeDeployment.instances), deployments_before)

            served = factory.serve(run_id)
            self.assertTrue(served["active_while_command_ran"])

            FakeDeployment.instances = []
            thread = SimpleNamespace(is_alive=lambda: True, join=lambda timeout: None)
            with patch.object(FakeDeployment, "start_proxy", lambda item, _port: setattr(item, "_proxy_thread", thread) or "http://127.0.0.1:1/"):
                with patch("factory.preview.exit_if_terminated", side_effect=SystemExit(143)), self.assertRaises(SystemExit):
                    factory.serve(run_id)
            self.assertTrue(FakeDeployment.instances[0].proxy_stopped)

            leftover = {"container": "factory-preview-left", "status": "failed"}

            def fail_cleanup(deployment, *_args):
                deployment.cleanup_status = {"status": "failed"}
                error = preview.PreviewError("preview container cleanup could not be confirmed")
                error.preview_leftover = leftover
                raise error

            with patch.object(FakeDeployment, "__exit__", fail_cleanup):
                served = factory.serve(run_id)
            self.assertEqual((served["status"], served["preview_leftover"]), ("cleanup_failed", leftover))

    def test_scoped_issue_and_stale_grant_fail_before_binding_or_cached_pass(self):
        factory, grant = self.scoped_factory()
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        attempts_before = factory.store.load(run_id)["stages"]["analyze"]["attempts"]
        stale_grant = replace(grant, runner_sha256="0" * 64)
        factory._self_host_grant = stale_grant
        with self.assertRaisesRegex(WorkflowError, "Self-host grant or runtime"):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["attempts"], attempts_before)

        factory._self_host_grant = grant
        factory.run_stage(run_id, "graph")
        self.write_issue(body="The approved body changed after the grant was pinned.")
        with self.assertRaisesRegex(WorkflowError, "Issue content"):
            factory.bind_issue(run_id, "example/project#7", self.fixture)
        state = factory.store.load(run_id)
        self.assertIsNone(state["issue"])

    def test_scoped_implementation_rejects_unlisted_path_before_branch_creation(self):
        factory, _grant = self.scoped_factory()
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "spec")
        original_respond = self.agent.respond

        def out_of_scope(stage, role, instructions, data, schema):
            response, metadata = original_respond(stage, role, instructions, data, schema)
            if stage == "implement" and role == "worker":
                response["edits"][0]["path"] = "index.html"
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=out_of_scope):
            with patch.object(workflow.branch, "create_review_branch") as create_branch:
                with self.assertRaisesRegex(StateError, "Stage implement failed"):
                    factory.run_stage(run_id, "implement")
                create_branch.assert_not_called()
        self.assertEqual(factory.store.load(run_id)["stages"]["implement"]["status"], "failed")

    def test_scoped_implementation_review_gets_no_files_beyond_the_grant(self):
        factory, _grant = self.scoped_factory()
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "spec")

        with patch.object(workflow, "_add_referencing_sources") as search:
            factory.run_stage(run_id, "implement")

        search.assert_not_called()

    def test_issue_asset_requires_matching_origin_and_approved_stages(self):
        run_id = self.factory.new_run()
        with self.assertRaises((WorkflowError, StateError)):
            self.factory.materialize_issue(run_id)
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(self.factory, run_id)
        self.factory.run_stage(run_id, "requirements")
        with self.assertRaises(WorkflowError):
            self.factory.materialize_issue(run_id)
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        self.factory.require_operator_approval(run_id, "requirements")
        with self.assertRaises(WorkflowError):
            self.factory.materialize_issue(run_id)
        self.factory.approve_stage(run_id, "requirements")
        relative = self.factory.materialize_issue(run_id)
        self.assertEqual(relative, "codekb/issues/issue-7.json")
        asset = json.loads((self.repo_root / relative).read_text())
        self.assertEqual(asset["through"], "requirements")
        self.assertEqual(asset["requirements"][0]["id"], "REQ-001")
        self.assertNotIn("Change the checkout page heading.", json.dumps(asset))
        self.assertNotIn("Update the checkout heading", json.dumps(asset))
        self.assertEqual(self.factory.materialize_issue(run_id), relative)
        self.factory.run_stage(run_id, "spec")
        self.factory.run_stage(run_id, "implement")
        self.factory.materialize_issue(run_id)
        upgraded = json.loads((self.repo_root / relative).read_text())
        self.assertEqual(upgraded["through"], "implement")
        self.assertEqual(upgraded["implementation_paths"], ["index.html"])
        self.assertEqual(upgraded["criteria"][0]["check_ids"], ["review-heading"])
        with self.assertRaises(knowledge.GraphPublicationError):
            self.factory.materialize_issue(run_id, "requirements")
        staged = self.git_text("diff", "--cached", "--name-only").splitlines()
        self.assertIn(relative, staged)
        self.assertNotIn("index.html", staged)
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            for stage in ("preview", "verify", "report"):
                self.factory.run_stage(run_id, stage)
        # The record of the referencing files is for the ledger, not for the report table.
        state = self.factory.store.load(run_id)
        record = workflow.REFERENCE_SOURCE_AUDIT_PREFIX + '{"supplied_paths":[],"omitted":[]}'
        state["reviews"]["implement"]["evidence"].append(record)
        self.assertNotIn(record, self.factory._report_markdown(run_id, state))
        self.factory.materialize_issue(run_id)
        complete = json.loads((self.repo_root / relative).read_text())
        self.assertEqual(complete["through"], "report")
        self.assertEqual(complete["report_status"], "passed")
        verified = self.factory.store.get_artifact(run_id, "verify")
        self.assertEqual(complete["verification_provenance"], {
            k: verified[k] for k in ("commit", "snapshot_digest", "recipe_digest")
        })
        invalid = copy.deepcopy(complete)
        invalid["verification_provenance"]["commit"] = "invalid"
        with self.assertRaises(WorkflowError):
            workflow._validate_issue_asset(invalid)
        legacy = copy.deepcopy(complete)
        del legacy["verification_provenance"]
        self.assertEqual(workflow._validate_issue_asset(legacy), complete["revision"])
        self.assertTrue(all(check["passed"] for check in complete["verification"]))
        self.assertNotIn("Checkout review", json.dumps(complete))
        self.assertNotIn("http://", json.dumps(complete))
        self.assertNotIn("content", complete)
        self.assertEqual(self.factory.materialize_issue(run_id), relative)

    def test_new_revision_preserves_completed_issue_until_replacement_is_ready(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        issue = workflow.sources.read_issue(self.repo, "example/project#7", self.fixture)
        asset = self.repo_root / "codekb/issues/issue-7.json"

        def start_run():
            run = self.factory.new_run()
            self.run_before_issue(run)
            with patch("factory.workflow.sources.read_issue", return_value=issue):
                self.factory.bind_issue(run, "example/project#7")
            self.triage_bound_issue(self.factory, run)
            return run

        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            first = start_run()
            old_factory = self.factory
            for stage in STAGES[2:]:
                self.factory.run_stage(first, stage)
            original = asset.read_bytes()
            first_revision = json.loads(original)["revision"]
            self.git("commit", "-m", "Save approved factory assets")
            self.repo = Repository(self.repo_root)
            self.factory = Factory(self.repo, self.agent, recipe())
            second = start_run()
            self.assertNotEqual(self.repo.revision, first_revision)
            for stage in STAGES[2:-1]:
                self.factory.run_stage(second, stage)
                self.assertEqual(asset.read_bytes(), original)
            self.factory.run_stage(second, "report")
        replacement = json.loads(asset.read_text())
        self.assertEqual(replacement["through"], "report")
        self.assertEqual(replacement["revision"], self.repo.revision)
        self.assertNotEqual(asset.read_bytes(), original)
        published = asset.read_bytes()
        old_factory.materialize_issue(first, "requirements", automatic=True)
        self.assertEqual(asset.read_bytes(), published)
        with self.assertRaises(knowledge.GraphPublicationError):
            old_factory.materialize_issue(first, "requirements")
        self.assertEqual(asset.read_bytes(), published)
        self.assertIn("codekb/issues/issue-7.json",
                      self.git_text("diff", "--cached", "--name-only").splitlines())

    def test_fresh_run_at_the_same_revision_can_advance_the_issue_checkpoint(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        issue = workflow.sources.read_issue(self.repo, "example/project#7", self.fixture)
        asset = self.repo_root / "codekb/issues/issue-7.json"

        def start_run():
            run = self.factory.new_run()
            self.run_before_issue(run)
            with patch("factory.workflow.sources.read_issue", return_value=issue):
                self.factory.bind_issue(run, "example/project#7")
            self.triage_bound_issue(self.factory, run)
            self.factory.run_stage(run, "requirements")
            return run

        first = start_run()
        original = json.loads(asset.read_text())
        respond = self.agent.respond

        def fresh_session(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if stage == "requirements" and role == "worker":
                response["summary"] = "Equivalent requirements from a fresh session."
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=fresh_session):
            second = start_run()
            self.factory.run_stage(second, "spec")
        advanced = json.loads(asset.read_text())
        self.assertEqual((advanced["through"], advanced["revision"]), ("spec", original["revision"]))
        self.assertNotEqual(advanced["stage_sha256"]["requirements"], original["stage_sha256"]["requirements"])
        with self.assertRaises(knowledge.GraphPublicationError):
            self.factory.materialize_issue(first, "requirements")
        # The older run keeps working, but never replaces the newer checkpoint.
        published = asset.read_bytes()
        self.factory.run_stage(first, "spec")
        self.factory.run_stage(first, "implement")
        self.assertEqual(asset.read_bytes(), published)
        for stage in ("spec", "implement"):
            with self.assertRaises(knowledge.GraphPublicationError):
                self.factory.materialize_issue(first, stage)
        self.assertEqual(asset.read_bytes(), published)
        # The order is unknown when no local run produced the saved requirements,
        # or when an attempt of an older version has no start time.
        history = [{"status": "passed", "artifact_sha256": "a" * 64}]
        legacy = {"stages": {"requirements": {"history": history}}}
        self.assertIsNone(self.factory.store.requirements_started_at(legacy, "a" * 64))
        history.append({"status": "passed", "artifact_sha256": "a" * 64, "started_at_ms": 5})
        self.assertEqual(self.factory.store.requirements_started_at(legacy, "a" * 64), 5)
        with patch.object(self.factory.store, "find_requirements_started_at", return_value=None):
            with self.assertRaises(knowledge.GraphPublicationError):
                self.factory.materialize_issue(first, "implement")
        self.assertEqual(asset.read_bytes(), published)
        # A different digest for a later stage of the same chain is still refused.
        changed = copy.deepcopy(advanced)
        changed["stage_sha256"]["spec"] = "0" * 64
        self.assertFalse(workflow._issue_asset_can_replace(advanced, changed))

    def test_issue_checkpoint_waits_for_implementation_risk_approval(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        issue = workflow.sources.read_issue(self.repo, "example/project#7", self.fixture)
        run_id = self.factory.new_run()
        self.run_before_issue(run_id)
        with patch("factory.workflow.sources.read_issue", return_value=issue):
            self.factory.bind_issue(run_id, "example/project#7")
        self.triage_bound_issue(self.factory, run_id)
        for stage in ("requirements", "spec"):
            self.factory.run_stage(run_id, stage)
        asset = self.repo_root / "codekb/issues/issue-7.json"
        with patch.object(self.factory.store, "risk_approval_status", return_value="pending"):
            self.factory.run_stage(run_id, "implement")
            self.assertEqual(json.loads(asset.read_text())["through"], "spec")
            with self.assertRaises(WorkflowError):
                self.factory.materialize_issue(run_id, "implement")
        self.factory.require_operator_approval(run_id, "implement")
        self.factory.approve_stage(run_id, "implement")
        self.assertEqual(json.loads(asset.read_text())["through"], "implement")

    def test_github_issue_asset_is_published_on_report(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        issue = workflow.sources.read_issue(self.repo, "example/project#7", self.fixture)
        run_id = self.factory.new_run()
        self.run_before_issue(run_id)
        with patch("factory.workflow.sources.read_issue", return_value=issue):
            self.factory.bind_issue(run_id, "example/project#7")
        self.triage_bound_issue(self.factory, run_id)
        asset = self.repo_root / "codekb/issues/issue-7.json"
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)
                self.assertEqual(json.loads(asset.read_text())["through"], stage)
        self.assertEqual(json.loads(asset.read_text())["through"], "report")
        original = asset.read_bytes()
        self.factory.run_stage(run_id, "requirements")
        self.assertEqual(asset.read_bytes(), original)
        get_artifact = self.factory.store.get_artifact

        def rerun_artifact(run, stage):
            artifact = get_artifact(run, stage)
            if stage == "requirements":
                artifact["summary"] = "A different summary for the same structured requirements."
            return artifact

        with patch.object(self.factory.store, "get_artifact", side_effect=rerun_artifact):
            self.factory.materialize_issue(run_id, automatic=True)
        self.assertEqual(asset.read_bytes(), original)

    def test_github_issue_asset_is_published_after_report_approval(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        issue = workflow.sources.read_issue(self.repo, "example/project#7", self.fixture)
        run_id = self.factory.new_run()
        self.run_before_issue(run_id)
        with patch("factory.workflow.sources.read_issue", return_value=issue):
            self.factory.bind_issue(run_id, "example/project#7")
        self.triage_bound_issue(self.factory, run_id)
        self.factory.require_operator_approval(run_id, "report")
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)
        asset = self.repo_root / "codekb/issues/issue-7.json"
        self.assertEqual(json.loads(asset.read_text())["through"], "verify")
        self.factory.approve_stage(run_id, "report")
        self.assertEqual(json.loads(asset.read_text())["through"], "report")
        self.assertIn("codekb/issues/issue-7.json", self.git_text("diff", "--cached", "--name-only").splitlines())

    def _run_to_requirements(self, factory):
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        return run_id

    def test_full_run_carries_the_largest_requirement_and_criteria_sets(self):
        agents = ManyRequirementAgents(workflow.MAX_REQUIREMENTS, workflow.MAX_CRITERIA)
        factory = Factory(self.repo, agents, recipe())
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            run_id = self._run_to_requirements(factory)
            for stage in STAGES[2:]:
                factory.run_stage(run_id, stage)
        state = factory.store.load(run_id)
        self.assertEqual(
            {stage: state["stages"][stage]["status"] for stage in STAGES},
            {stage: "passed" for stage in STAGES},
        )
        self.assertEqual(len(state["stages"]["requirements"]["artifact"]["requirements"]), 24)
        self.assertEqual(len(state["stages"]["spec"]["artifact"]["criteria"]), 40)
        status = cli._safe_status(factory.status(run_id))
        self.assertEqual(status["stages"]["report"]["status"], "passed")
        self.assertIsNotNone(status.get("acceptance_mapping"))
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        asset = json.loads((self.repo_root / factory.materialize_issue(run_id)).read_text())
        self.assertEqual(len(asset["requirements"]), 24)
        worker = next(
            call for call in agents.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        self.assertIn("every numbered item", worker["instructions"])
        self.assertIn("at most 24 requirements", " ".join(worker["instructions"].split()))

    def test_one_requirement_or_criterion_over_the_limit_is_refused(self):
        for requirements, criteria, stage in ((25, 25, "requirements"), (24, 41, "spec")):
            with self.subTest(stage=stage):
                factory = Factory(self.repo, ManyRequirementAgents(requirements, criteria), recipe())
                run_id = self._run_to_requirements(factory)
                if stage == "spec":
                    factory.run_stage(run_id, "requirements")
                with self.assertRaisesRegex(StateError, "schema"):
                    factory.run_stage(run_id, stage)

    def test_blocked_large_sets_keep_their_repair_data(self):
        agents = ManyRequirementAgents(24, 40, block_once={"requirements", "spec"})
        factory = Factory(self.repo, agents, recipe())
        run_id = self._run_to_requirements(factory)
        with self.assertRaisesRegex(StateError, "blocked"):
            factory.run_stage(run_id, "requirements", auto_repair=False)
        factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        with self.assertRaisesRegex(StateError, "blocked"):
            factory.run_stage(run_id, "spec", auto_repair=False)
        status = cli._safe_status(factory.status(run_id))
        self.assertEqual(status["stages"]["spec"]["status"], "blocked")
        attempts = factory.store.review_notes_report(run_id)
        self.assertEqual(
            [(item["stage"], item["available"]) for item in attempts],
            [("requirements", True), ("spec", True)],
        )
        self.assertEqual(attempts[0]["requirement_count"], 24)
        factory.run_stage(run_id, "spec", retry_reason="review_feedback_applied")
        self.assertEqual(factory.status(run_id)["stages"]["spec"]["status"], "passed")

    def test_automatic_repair_completes_large_sets(self):
        agents = ManyRequirementAgents(24, 40, block_once={"requirements", "spec"})
        factory = Factory(self.repo, agents, recipe())
        run_id = self._run_to_requirements(factory)
        for stage in ("requirements", "spec"):
            factory.run_stage(run_id, stage)
            saved = factory.store.load(run_id)["stages"][stage]
            self.assertEqual((saved["status"], saved["attempts"]), ("passed", 2))

    def test_full_reviewed_run_saves_safe_report_and_serves_verified_snapshot(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.factory.run_stage(run_id, "analyze")
            self.factory.run_stage(run_id, "graph")

            with self.assertRaisesRegex(StateError, "issue"):
                self.factory.run_stage(run_id, "requirements")
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(self.factory, run_id)
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)

            state = self.factory.store.load(run_id)
            self.assertEqual(
                {stage: state["stages"][stage]["status"] for stage in STAGES},
                {stage: "passed" for stage in STAGES},
            )
            normalized_recipe_digest = workflow._canonical_digest(
                workflow.preview.normalize_recipe(self.factory.recipe)
            )
            spec_artifact = state["stages"]["spec"]["artifact"]
            preview_artifact = state["stages"]["preview"]["artifact"]
            verify_artifact = state["stages"]["verify"]["artifact"]
            acceptance_plan_sha256 = spec_artifact["acceptance_plan_sha256"]
            self.assertEqual(spec_artifact["recipe_digest"], normalized_recipe_digest)
            self.assertEqual(preview_artifact["acceptance_plan_sha256"], acceptance_plan_sha256)
            self.assertEqual(verify_artifact["acceptance_plan_sha256"], acceptance_plan_sha256)
            self.assertIn(
                "acceptance_plan_binding",
                [item["id"] for item in state["checks"]["verify"]],
            )
            self.assertTrue(
                next(
                    item
                    for item in state["checks"]["verify"]
                    if item["id"] == "acceptance_plan_binding"
                )["passed"]
            )
            self.assertEqual(len({review["session_id"] for review in state["reviews"].values()}), len(STAGES))
            self.assertEqual(self.git_text("rev-parse", "HEAD"), self.repo.revision)
            branch_record = state["stages"]["preview"]["artifact"]
            self.assertEqual(
                self.git_text("rev-parse", f"refs/heads/{branch_record['branch']}^"),
                self.repo.revision,
            )
            self.assertEqual(
                self.git_text("show", f"{branch_record['branch']}:index.html"),
                "<h1>Checkout review</h1>",
            )
            self.assertEqual(
                {item["category"] for item in state["stages"]["verify"]["artifact"]["checks"]},
                {"static", "acceptance", "red_team"},
            )

            req_review = next(
                call for call in self.agent.calls
                if call["stage"] == "requirements" and call["role"] == "reviewer"
            )
            self.assertIn("Please change the heading", req_review["data"]["prerequisites"]["issue"]["body_excerpt"])
            self.assertTrue(req_review["data"]["prerequisites"]["pinned_source_files"])
            analysis_artifact = state["stages"]["analyze"]["artifact"]
            requirements_worker = next(
                call for call in self.agent.calls
                if call["stage"] == "requirements" and call["role"] == "worker"
            )
            expected_source_context = requirements_worker["data"]["source_files"]
            self.assertEqual(
                req_review["data"]["prerequisites"]["pinned_source_files"],
                expected_source_context,
            )
            for item in expected_source_context:
                source = self.git("cat-file", "blob", item["blob"]).stdout.decode(
                    "utf-8", "strict"
                )
                self.assertEqual(item["content"], source)
                self.assertEqual(item["size"], len(source.encode("utf-8")))
                self.assertEqual(
                    item["blob"],
                    self.git_text("rev-parse", f"{state['revision']}:{item['path']}"),
                )
                self.assertNotIn("excerpt", item)
            analyze_review = next(
                call for call in self.agent.calls
                if call["stage"] == "analyze" and call["role"] == "reviewer"
            )
            self.assertEqual(
                analyze_review["data"]["prerequisites"]["pinned_source_files"],
                expected_source_context,
            )
            graph_review = next(
                call for call in self.agent.calls
                if call["stage"] == "graph" and call["role"] == "reviewer"
            )
            self.assertEqual(
                graph_review["data"]["prerequisites"]["approved_analysis"],
                workflow._review_summary("analyze", analysis_artifact),
            )
            spec_review = next(
                call for call in self.agent.calls
                if call["stage"] == "spec" and call["role"] == "reviewer"
            )
            self.assertEqual(
                spec_review["data"]["prerequisites"]["approved_requirements"]["requirements"][0]["id"],
                "REQ-001",
            )
            implement_review = next(
                call for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "reviewer"
            )
            self.assertEqual(
                implement_review["data"]["prerequisites"]["approved_specification"]["criteria"][0]["id"],
                "AC-001",
            )
            preview_review = next(
                call for call in self.agent.calls
                if call["stage"] == "preview" and call["role"] == "reviewer"
            )
            self.assertIn(
                "<h1>Checkout review</h1>",
                preview_review["data"]["prerequisites"]["approved_implementation"]["edits"][0]["content"],
            )

            report_path = self.factory.store.run_dir(run_id) / "report.md"
            report = report_path.read_text(encoding="utf-8")
            self.assertIn(branch_record["commit"], report)
            self.assertIn("Update the checkout page heading.", report)
            self.assertIn("review-heading", report)
            self.assertIn("http://127.0.0.1:41999/", report)
            self.assertIn(f"factory serve --repo . --run {run_id}", report)
            self.assertIn("Evidence digests", report)
            self.assertNotIn("Please change the heading shown", report)
            self.assertNotIn("<h1>Checkout review</h1>", report)
            self.assertNotIn("UNREVIEWED", report)

            status_json = json.dumps(self.factory.status(run_id), ensure_ascii=False)
            self.assertNotIn("body_excerpt", status_json)
            self.assertNotIn("Please change the heading", status_json)
            self.assertNotIn("<h1>", status_json)
            status_mapping = self.factory.status(run_id)["acceptance_mapping"]
            self.assertEqual(status_mapping["plan_sha256"], acceptance_plan_sha256)
            self.assertEqual(self.factory.query(run_id, "index.html")["revision"], self.repo.revision)

            verified_deployments = list(FakeDeployment.instances)
            self.assertTrue(
                any(item.recipe["image"] == _IMAGE_ID for item in verified_deployments),
                "verify should replay the immutable image ID",
            )
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                with patch("sys.stderr", new=io.StringIO()):
                    served = self.factory.serve(run_id, port=0)
            self.assertEqual(served["status"], "stopped")
            self.assertTrue(served["active_while_command_ran"])
            self.assertEqual(FakeDeployment.instances[0].recipe["image"], _IMAGE_ID)
            self.assertTrue(all(item.proxy_stopped for item in FakeDeployment.instances))

    @stops_at_a_block
    def test_worker_retry_preserves_block_feedback_across_failure_and_changed_artifact(self):
        class FeedbackRetryAgents(FixtureAgents):
            failed_after_block = False
            feedback_payloads = []

            def respond(inner_self, stage, role, instructions, data, schema):
                feedback = data.get("prior_attempt_feedback") if isinstance(data, dict) else None
                if stage == "requirements" and role == "worker" and feedback:
                    inner_self.feedback_payloads.append(feedback)
                    if not inner_self.failed_after_block:
                        inner_self.failed_after_block = True
                        raise AgentResponseContractError("fixture failure after BLOCK feedback")
                    response, metadata = super(FeedbackRetryAgents, inner_self).respond(
                        stage, role, instructions, data, schema
                    )
                    response["requirements"][0]["text"] += " New independent evidence was applied."
                    return response, metadata
                return super(FeedbackRetryAgents, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agent = FeedbackRetryAgents(block_once={"requirements"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.run_stage(run_id, "requirements")
            with self.assertRaisesRegex(StateError, "Stage requirements failed"):
                factory.run_stage(
                    run_id,
                    "requirements",
                    retry_reason="review_feedback_applied",
                )
            result = factory.run_stage(
                run_id,
                "requirements",
                retry_reason="review_feedback_applied",
            )
        self.assertEqual(result["requirements"][0]["id"], "REQ-001")
        worker_calls = [
            call for call in agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        ]
        self.assertIsNone(worker_calls[0]["data"]["prior_attempt_feedback"])
        expected_feedback = {
                "attempt": 1,
                "reason_code": "requirement_mismatch",
                "feedback_ids": ["REQ-001"],
                "failed_check_ids": [],
                "feedback_status": "identified",
                "feedback_evidence": [
                    {"id": "REQ-001", "provenance": "candidate_requirement"}
                ],
                "review_sha256": factory.store.load(run_id)["stages"]["requirements"]["history"][0]["review_sha256"],
        }
        first_history = factory.store.load(run_id)["stages"]["requirements"]["history"][0]
        repair_context = factory.store.requirement_repair_context(run_id, first_history)
        self.assertTrue(repair_context["available"])
        expected_feedback["requirement_repair"] = {
            key: repair_context[key]
            for key in (
                "attempt",
                "input_sha256",
                "artifact_sha256",
                "review_sha256",
                "findings",
                "evidence_ids",
            )
        }
        self.assertEqual(worker_calls[1]["data"]["prior_attempt_feedback"], expected_feedback)
        self.assertEqual(agent.feedback_payloads, [expected_feedback, expected_feedback])
        retry_json = json.dumps(agent.feedback_payloads)
        self.assertNotIn("Change the checkout page heading.", retry_json)
        state = factory.store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["attempts"], 3)
        self.assertEqual(
            [entry["status"] for entry in state["stages"]["requirements"]["history"]],
            ["blocked", "failed", "passed"],
        )
        self.assertEqual(
            state["stages"]["requirements"]["history"][1]["prior_block"]["feedback_ids"],
            ["REQ-001"],
        )
        self.assertEqual(state["reviews"]["requirements"]["reason_code"], "none")

    def test_stage_gates_wrong_branch_sha_and_snapshot_orphan_retry(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_before_issue(run_id)
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(self.factory, run_id)
            self.factory.run_stage(run_id, "requirements")
            self.factory.run_stage(run_id, "spec")
            with self.assertRaises(StateError):
                self.factory.run_stage(run_id, "preview")
            self.factory.run_stage(run_id, "implement")

            parent = self.factory._snapshot_parent(run_id)
            orphan = parent / "snapshot-1-deadbeefcafe"
            orphan.mkdir()
            (orphan / "orphan.txt").write_text("leave unknown crash output untouched", encoding="utf-8")

            bad_result = {
                "branch": f"factory/{run_id}",
                "commit": "b" * 40,
                "revision": "f" * 40,
                "tree": "c" * 40,
                "edits": [],
                "deleted_paths": [],
            }
            with patch.object(workflow.branch, "create_review_branch", return_value=bad_result):
                with patch.object(workflow.branch, "export_snapshot") as export:
                    with self.assertRaisesRegex(StateError, "pinned source revision"):
                        self.factory.run_stage(run_id, "preview")
                    export.assert_not_called()
            self.assertEqual(self.factory.store.load(run_id)["stages"]["preview"]["status"], "failed")

            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                artifact = self.factory.run_stage(run_id, "preview")
            self.assertTrue(orphan.exists())
            self.assertNotEqual(Path(artifact["snapshot_path"]).name, orphan.name)

    def _assert_preview_export_failure_residue(
        self, *, preserve_candidate_ref: bool, expected_residue: str
    ):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_implementation(run_id)
            FakeDeployment.instances = []
            ref_cleanup = (
                patch.object(self.factory, "_delete_candidate_ref")
                if preserve_candidate_ref
                else contextlib.nullcontext()
            )
            with ref_cleanup:
                with patch.object(
                    workflow.branch,
                    "export_snapshot",
                    side_effect=workflow.branch.BranchError("synthetic fixture export failure"),
                ):
                    with self.assertRaisesRegex(StateError, "Stage preview failed"):
                        self.factory.run_stage(run_id, "preview")

        state_before_status = self.factory.store.load(run_id)
        self.assertEqual(state_before_status["stages"]["preview"]["status"], "failed")
        self.assertNotIn("artifact", state_before_status["stages"]["preview"])
        self.assertEqual(FakeDeployment.instances, [])

        real_status = self.factory.status(run_id)
        self.assertEqual(real_status["branch_residue"]["status"], expected_residue)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                factory_factory=lambda *_args: self.factory,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        safe_status = json.loads(stdout.getvalue())["status"]
        self.assertEqual(safe_status["branch_residue"]["status"], expected_residue)
        self.assertEqual(safe_status["stages"]["preview"]["status"], "failed")
        self.assertIsNone(safe_status["preview"])
        self.assertIsNone(safe_status["branch"])
        self.assertEqual(safe_status["preview_trust"]["external_recipe"], "not_approved")
        self.assertEqual(safe_status["preview_trust"]["authorization"], "not_approved")
        self.assertEqual(self.factory.store.load(run_id), state_before_status)

    def test_preview_export_failure_reports_unadopted_branch_without_approval(self):
        self._assert_preview_export_failure_residue(
            preserve_candidate_ref=True,
            expected_residue="unadopted_candidate",
        )

    def test_preview_export_failure_reports_cleaned_absence_without_approval(self):
        self._assert_preview_export_failure_residue(
            preserve_candidate_ref=False,
            expected_residue="absent",
        )

    def test_preview_candidate_growth_is_classified_and_cleans_up_before_docker(self):
        run_id = self.factory.new_run()
        self.run_through_implementation(run_id)
        base_bytes = sum(
            len(self.git("show", f"{self.repo.revision}:{path}").stdout)
            for path in ("index.html", "README.md")
        )
        candidate_bytes = base_bytes - len(b"<h1>Checkout</h1>\n") + len(b"<h1>Checkout review</h1>\n")
        recipe_path = self.root / "preview-recipe.json"
        recipe_path.write_text(json.dumps(recipe()), encoding="utf-8")
        calls_before = len(self.agent.calls)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(workflow.branch, "MAX_SNAPSHOT_TOTAL_BYTES", base_bytes),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                ["stage", "preview", "--repo", str(self.repo_root), "--run", run_id,
                 "--recipe", str(recipe_path), "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: self.factory,
            )
        self.assertNotEqual(code, 0)
        diagnostic = json.loads(stderr.getvalue())
        self.assertEqual(diagnostic["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(diagnostic["snapshot_capacity"], {
            "total_bytes": candidate_bytes, "limit_bytes": base_bytes,
            "total_files": 2, "limit_files": 2_000,
        })
        self.assertEqual(len(self.agent.calls), calls_before)
        self.assertEqual(FakeDeployment.instances, [])
        saved = self.factory.store.load(run_id)["stages"]["preview"]
        self.assertEqual(saved["status"], "failed")
        self.assertNotIn("artifact", saved)
        self.assertEqual(saved["history"][-1]["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(saved["history"][-1]["snapshot_capacity"], {
            "total_bytes": candidate_bytes, "limit_bytes": base_bytes,
            "total_files": 2, "limit_files": 2_000,
        })
        self.assertEqual(self.factory.status(run_id)["branch_residue"]["status"], "absent")
        self.assertEqual(list(self.factory._snapshot_parent(run_id).iterdir()), [])
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                factory_factory=lambda *_args, **_kwargs: self.factory,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        status = json.loads(stdout.getvalue())["status"]["stages"]["preview"]
        self.assertEqual(status["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(status["history"][-1]["snapshot_capacity"], saved["history"][-1]["snapshot_capacity"])
        for invalid in (True, -1, "PRIVATE", 2**127):
            with self.subTest(invalid=invalid):
                corrupt = copy.deepcopy(self.factory.store.load(run_id))
                corrupt["stages"]["preview"]["history"][-1]["snapshot_capacity"]["total_bytes"] = invalid
                with self.assertRaises(StateError):
                    self.factory.store._validate_state(corrupt, run_id)

    def test_direct_preview_refuses_oversized_base_before_edits_and_docker(self):
        run_id = self.factory.new_run()
        self.run_through_implementation(run_id)
        recipe_path = self.root / "preview-recipe.json"
        recipe_path.write_text(json.dumps(recipe()), encoding="utf-8")
        calls_before = len(self.agent.calls)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(workflow.branch, "MAX_SNAPSHOT_FILES", 1),
            patch.object(workflow.branch, "validate_edits") as validate,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                ["stage", "preview", "--repo", str(self.repo_root), "--run", run_id,
                 "--recipe", str(recipe_path), "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: self.factory,
            )
        self.assertNotEqual(code, 0)
        diagnostic = json.loads(stderr.getvalue())
        self.assertEqual(diagnostic["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(diagnostic["snapshot_capacity"]["total_files"], 2)
        self.assertEqual(diagnostic["snapshot_capacity"]["limit_files"], 1)
        saved = self.factory.store.load(run_id)["stages"]["preview"]
        self.assertEqual(saved["history"][-1]["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(saved["history"][-1]["snapshot_capacity"], diagnostic["snapshot_capacity"])
        validate.assert_not_called()
        self.assertEqual(len(self.agent.calls), calls_before)
        self.assertEqual(FakeDeployment.instances, [])
        self.assertEqual(self.factory.status(run_id)["branch_residue"]["status"], "absent")

    def test_deterministic_test_failure_blocks_reviewer_pass_and_retry_reuses_branch(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_implementation(run_id)
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                self.factory.run_stage(run_id, "preview")
                FakeDeployment.checks_pass = False
                try:
                    with self.assertRaisesRegex(StateError, "blocked by review"):
                        self.factory.run_stage(run_id, "verify")
                    failed = self.factory.store.load(run_id)
                    self.assertEqual(failed["reviews"]["verify"]["verdict"], "BLOCK")
                    self.assertEqual(failed["reviews"]["verify"]["reason_code"], "failed_check")
                    self.assertIn("test:review-heading", failed["reviews"]["verify"]["feedback_ids"])
                    self.assertFalse(
                        next(
                            item for item in failed["checks"]["verify"]
                            if item["id"] == "test:review-heading"
                        )["passed"]
                    )
                finally:
                    FakeDeployment.checks_pass = True
                self.factory.run_stage(
                    run_id, "verify", retry_reason="environment_recovered"
                )
            state = self.factory.store.load(run_id)
            self.assertEqual(state["stages"]["verify"]["status"], "passed")
            self.assertEqual(
                self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
                f"refs/heads/factory/{run_id}",
            )

    def test_blocked_preview_review_removes_its_candidate_and_rejects_exact_replay(self):
        agent = FixtureAgents(block_once={"preview"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement"):
                factory.run_stage(run_id, stage)
            parent = factory._snapshot_parent(run_id)
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "preview")
                self.assertFalse(list(parent.glob("snapshot-*")))
                with self.assertRaisesRegex(StateError, "same stage artifact was already blocked"):
                    factory.run_stage(run_id, "preview")
        self.assertFalse(list(parent.glob("snapshot-*")))
        reviewer = next(call for call in agent.calls if (call["stage"], call["role"]) == ("preview", "reviewer"))
        self.assertNotIn("snapshot_manifest", reviewer["data"]["artifact"])
        self.assertIn("list of exported files (snapshot_manifest) is intentionally not shown", reviewer["instructions"])
        self.assertIn("not by itself a reason to BLOCK", reviewer["instructions"])
        self.assertIn("so no other path changed", reviewer["instructions"])
        self.assertEqual(
            reviewer["data"]["host_checks"],
            [
                {"id": identifier, "passed": True}
                for identifier in (
                    "branch_parent", "snapshot_manifest", "preview_health",
                    "operator_scenario", "acceptance_plan_binding",
                )
            ],
        )
        self.assertFalse(any(
            "host_checks" in call["data"] for call in agent.calls
            if (call["stage"], call["role"]) != ("preview", "reviewer")
        ))
        state = factory.store.load(run_id)
        self.assertEqual(
            [item["status"] for item in state["stages"]["preview"]["history"]],
            ["blocked", "failed"],
        )
        # The BLOCK is still in force, so the reviewed commit is kept.
        self.assertEqual(
            self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
            f"refs/heads/factory/{run_id}",
        )

    def test_unchanged_preview_is_refused_on_every_rerun_as_time_passes(self):
        agent = FixtureAgents(block_once={"preview"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        real_time = time.time
        elapsed = [0]
        gates = []
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name), patch(
            "time.time", lambda: real_time() + elapsed[0]
        ):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement"):
                factory.run_stage(run_id, stage)
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                for attempt, expected in enumerate(
                    ("blocked by review", "already blocked", "already blocked"), start=1
                ):
                    elapsed[0] = attempt * 3_600
                    with self.assertRaisesRegex(StateError, expected):
                        factory.run_stage(
                            run_id,
                            "preview",
                            retry_reason=None if attempt == 1 else "review_feedback_applied",
                        )
                    status = factory.status(run_id)
                    shown = cli._safe_status(status)
                    self.assertEqual(cli._safe_status(shown)["stop_gate"], shown["stop_gate"])
                    gates.append(shown["stop_gate"])
        self.assertEqual(
            len([call for call in agent.calls if (call["stage"], call["role"]) == ("preview", "reviewer")]), 1
        )
        for gate in gates[:2]:
            self.assertIn("start a new run", gate["next_action"])
            self.assertIn("refused", gate["next_action"])
            self.assertNotIn("explicitly rerun", gate["next_action"])
        self.assertEqual([gate["attempts_remaining"] for gate in gates], [2, 1, 0])
        self.assertIn("attempt limit", gates[2]["next_action"])

    def test_block_of_a_time_dated_commit_survives_a_later_failure_or_interrupt(self):
        # Earlier releases dated the review commit with the current time, so it cannot be rebuilt.
        class Interrupted(FakeDeployment):
            def start_proxy(self, _port=0):
                raise KeyboardInterrupt

        for label, deployment, error in (
            ("replay refusal", FakeDeployment, StateError),
            ("interrupt", Interrupted, KeyboardInterrupt),
        ):
            with self.subTest(label):
                agent = FixtureAgents(block_once={"preview"})
                factory = Factory(self.repo, agent, recipe())
                run_id = factory.new_run()
                ref = f"refs/heads/factory/{run_id}"
                with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
                    factory.run_stage(run_id, "analyze")
                    factory.run_stage(run_id, "graph")
                    factory.bind_issue(run_id, "example/project#7", self.fixture)
                    self.triage_bound_issue(factory, run_id)
                    for stage in ("requirements", "spec", "implement"):
                        factory.run_stage(run_id, stage)
                    with patch("factory.workflow.preview.deployment", FakeDeployment), patch(
                        "factory.branch._commit_timestamp", return_value="1000000000"
                    ):
                        with self.assertRaisesRegex(StateError, "blocked by review"):
                            factory.run_stage(run_id, "preview")
                    blocked_commit = self.git_text("rev-parse", ref)
                    with patch("factory.workflow.preview.deployment", deployment):
                        with self.assertRaises(error):
                            factory.run_stage(run_id, "preview", retry_reason="review_feedback_applied")
                    self.assertEqual(self.git_text("rev-parse", ref), blocked_commit)
                    with patch("factory.workflow.preview.deployment", FakeDeployment):
                        with self.assertRaisesRegex(StateError, "already blocked"):
                            factory.run_stage(run_id, "preview", retry_reason="review_feedback_applied")
                self.assertEqual(
                    len([c for c in agent.calls if (c["stage"], c["role"]) == ("preview", "reviewer")]), 1
                )

    def test_preview_timeout_auto_retry_removes_the_timed_out_snapshot(self):
        class TimeoutPreviewReviewOnce(FixtureAgents):
            def __init__(inner_self):
                super().__init__()
                inner_self.preview_review_timeouts = 0

            def respond(inner_self, stage, role, instructions, data, schema):
                if (
                    stage == "preview"
                    and role == "reviewer"
                    and inner_self.preview_review_timeouts == 0
                ):
                    inner_self.preview_review_timeouts += 1
                    raise AgentTimeoutError("synthetic preview review timeout")
                return super(TimeoutPreviewReviewOnce, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agent = TimeoutPreviewReviewOnce()
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement"):
                factory.run_stage(run_id, stage)
            parent = factory._snapshot_parent(run_id)
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                artifact = factory.run_stage(run_id, "preview")
            self.assertEqual(agent.preview_review_timeouts, 1)
            remaining = sorted(path.name for path in parent.glob("snapshot-*"))
            self.assertEqual(remaining, [Path(artifact["snapshot_path"]).name])
            self.assertTrue(remaining[0].startswith("snapshot-2-"))
            state = factory.store.load(run_id)
            self.assertEqual(
                [item["status"] for item in state["stages"]["preview"]["history"]],
                ["failed", "passed"],
            )
            self.assertEqual(
                state["stages"]["preview"]["history"][0]["failure_class"], "model_timeout"
            )
            self.assertEqual(
                factory._snapshot_residue_status(run_id, state)["orphaned"], 0
            )
            self.assertEqual(
                self.git_text("rev-parse", f"refs/heads/factory/{run_id}"),
                artifact["commit"],
            )

    def test_missing_recipe_category_stops_before_branch_or_deploy(self):
        incomplete = Factory(self.repo, FixtureAgents(), recipe(include_red_team=False))
        run_id = incomplete.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            incomplete.run_stage(run_id, "analyze")
            incomplete.run_stage(run_id, "graph")
            incomplete.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(incomplete, run_id)
            for stage in ("requirements", "spec", "implement"):
                incomplete.run_stage(run_id, stage)
            with patch.object(workflow.branch, "create_review_branch") as create_branch:
                with self.assertRaisesRegex(StateError, "static, acceptance, and red_team"):
                    incomplete.run_stage(run_id, "preview")
                create_branch.assert_not_called()

    def test_obvious_issue_credential_is_blocked_before_persistence(self):
        self.write_issue(body=f"do not persist ghp_{'A' * 35}")
        run_id = self.factory.new_run()
        with self.assertRaisesRegex(WorkflowError, "credential-like"):
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.assertIsNone(self.factory.store.load(run_id)["issue"])

    def test_graph_pass_feedback_contradiction_gets_fresh_typed_review(self):
        invalid_marker = "SYNTHETIC_INVALID_GRAPH_REVIEW_91f8"
        initial = {
            "verdict": "PASS",
            "evidence": [invalid_marker],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        followup = {
            "verdict": "PASS",
            "evidence": ["The pinned graph and approved analysis revisions match."],
            "reason_code": "none",
            "feedback_ids": [],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The graph revision matches the approved analysis revision.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run([initial, followup])

        factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        self.assertEqual(state["stages"]["graph"]["status"], "passed")
        self.assertEqual(review["verdict"], "PASS")
        audit = review["graph_recheck"]
        self.assertEqual(audit["ids"], ["graph_revision"])
        self.assertEqual(audit["dispositions"][0]["id"], "graph_revision")
        self.assertEqual(audit["dispositions"][0]["disposition"], "cleared")
        self.assertRegex(audit["dispositions"][0]["evidence_sha256"], r"^[0-9a-f]{64}$")

        graph_review_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(len(graph_review_calls), 2)
        self.assertNotEqual(graph_review_calls[0]["session_id"], graph_review_calls[1]["session_id"])
        for key in ("artifact", "prerequisites", "feedback_registry"):
            self.assertEqual(graph_review_calls[0]["data"][key], graph_review_calls[1]["data"][key])
        self.assertEqual(
            graph_review_calls[1]["data"]["prior_attempt_feedback"],
            graph_review_calls[0]["data"]["prior_attempt_feedback"],
        )
        self.assertEqual(
            graph_review_calls[1]["data"]["recheck_feedback_ids"], ["graph_revision"]
        )
        self.assertIn(
            "PASS is allowed only",
            graph_review_calls[0]["schema"]["properties"]["verdict"]["description"],
        )
        self.assertIn(
            "PASS requires an empty list",
            graph_review_calls[0]["schema"]["properties"]["feedback_ids"]["description"],
        )
        self.assertNotIn("rechecked_feedback", graph_review_calls[0]["schema"]["properties"])
        followup_fields = graph_review_calls[1]["schema"]["properties"]["rechecked_feedback"]
        self.assertEqual(
            set(followup_fields["items"]["properties"]),
            {"id", "disposition", "evidence"},
        )
        self.assertIn("rechecked_feedback", graph_review_calls[1]["schema"]["required"])
        self.assertIn("every listed ID is cleared", graph_review_calls[1]["instructions"])
        self.assertIn(
            "prior_attempt_feedback is history only, not evidence",
            graph_review_calls[1]["instructions"],
        )
        self.assertNotIn(invalid_marker, json.dumps(graph_review_calls[1], ensure_ascii=False))
        self.assertNotIn(invalid_marker, json.dumps(state, ensure_ascii=False))
        self.assertNotIn("graph", state.get("operator_approvals", {}))

        analyze_review = next(
            call for call in agents.calls if call["stage"] == "analyze" and call["role"] == "reviewer"
        )
        self.assertNotIn("rechecked_feedback", analyze_review["schema"]["properties"])
        self.assertNotIn("recheck_feedback_ids", analyze_review["instructions"])

    @staticmethod
    def _registry_graph(edge_count, node_count=30):
        nodes = [
            {"id": f"file:m{index}.py", "kind": "file", "path": f"m{index}.py",
             "blob": "a" * 40, "size": 1}
            for index in range(node_count)
        ]
        edges = [
            {"id": f"edge:{index:024x}", "kind": "imports",
             "source": nodes[index % node_count]["id"],
             "target": nodes[(index + 1) % node_count]["id"]}
            for index in range(edge_count)
        ]
        return {"revision": "b" * 40, "nodes": nodes, "edges": edges, "summary": {}}

    @staticmethod
    def _graph_registry(graph, *, older=False, state=None, checks=None):
        # Older versions cut the sorted list, which is still the result without a summary.
        summary = {} if older else {"graph_summary": workflow._review_summary("graph", graph)}
        return workflow._review_feedback_registry(
            "graph",
            state or {"stages": {}},
            graph,
            checks or [{"id": "graph_revision"}],
            [],
            **summary,
        )

    def _commit_over_cap_graph(self):
        for index in range(16):
            (self.repo_root / f"lib{index}.py").write_text(f"VALUE = {index}\n", encoding="utf-8")
        imports = "".join(f"import lib{index}\n" for index in range(16))
        for index in range(20):
            (self.repo_root / f"app{index}.py").write_text(imports, encoding="utf-8")
        self.git("add", "--", "*.py")
        self.git("commit", "-m", "add a graph with more than 256 edges")
        self.repo = Repository(self.repo_root)
        graph = workflow.sources.build_graph(
            workflow.sources.analyze(self.repo, self.repo.revision)
        )
        self.assertGreater(len(graph["edges"]), workflow.MAX_FEEDBACK_REGISTRY_IDS)
        return graph

    def test_feedback_registry_under_the_cap_matches_the_older_bytes(self):
        graph = self._registry_graph(2, node_count=3)
        registry = workflow._review_feedback_registry(
            "graph", {"stages": {}}, graph,
            [{"id": "graph_revision"}, {"id": "test:unit"}], [{"id": "ev-1"}],
            graph_summary=workflow._review_summary("graph", graph),
        )
        # Digest recorded from the code before graph IDs were ranked.
        self.assertEqual(
            workflow._canonical_digest(registry),
            "56b94af2fdea56166c91812da07fb6fee174cc9739b11cec22fdea2006344116",
        )
        full = self._registry_graph(workflow.MAX_FEEDBACK_REGISTRY_IDS - 31)
        self.assertEqual(len(self._graph_registry(full)), workflow.MAX_FEEDBACK_REGISTRY_IDS)
        self.assertEqual(self._graph_registry(full), self._graph_registry(full, older=True))
        over = self._registry_graph(workflow.MAX_FEEDBACK_REGISTRY_IDS - 30)
        self.assertEqual(len(self._graph_registry(over)), workflow.MAX_FEEDBACK_REGISTRY_IDS)
        self.assertNotEqual(self._graph_registry(over), self._graph_registry(over, older=True))

    def test_feedback_registry_over_the_cap_keeps_checks_requirements_and_shown_graph_ids(self):
        graph = self._registry_graph(400)
        # The last edge in ID order is the first one shown to the reviewer.
        graph["edges"].reverse()
        state = {"stages": {
            "requirements": {"artifact": {"requirements": [{"id": "REQ-001"}]}},
            "spec": {"artifact": {"criteria": [
                {"id": "AC-001", "requirement_id": "REQ-001", "check_ids": ["unit"]}
            ]}},
        }}
        checks = [{"id": "graph_revision"}, {"id": "test:unit"}]
        registry = self._graph_registry(graph, state=state, checks=checks)
        self.assertEqual(state_module._feedback_registry_record(registry, "graph"), registry)
        self.assertEqual(len(registry), workflow.MAX_FEEDBACK_REGISTRY_IDS)
        ids = {item["id"] for item in registry}
        summary = workflow._review_summary("graph", graph)
        self.assertTrue(summary["edges"]["items"])
        shown = {
            item["id"]
            for name in ("nodes", "edges", "node_inventory") for item in summary[name]["items"]
        }
        self.assertLessEqual(
            shown | {"graph_revision", "test:unit", "unit", "REQ-001", "AC-001"}, ids
        )
        other_edges = sorted({item["id"] for item in graph["edges"]} - shown)
        kept = sorted(ids.intersection(other_edges))
        self.assertTrue(kept)
        self.assertEqual(kept, other_edges[:len(kept)])

    def test_graph_over_the_cap_can_recheck_a_deterministic_check_id(self):
        self._commit_over_cap_graph()
        finding = {
            "verdict": "PASS", "evidence": ["A check needs another look."],
            "reason_code": "none", "feedback_ids": ["graph_revision"],
        }
        cleared = {
            "verdict": "PASS", "evidence": ["The revisions match."],
            "reason_code": "none", "feedback_ids": [],
            "rechecked_feedback": [{
                "id": "graph_revision", "disposition": "cleared",
                "evidence": "The graph revision matches the approved analysis.",
            }],
        }
        factory, agents, run_id = self._synthetic_graph_run([finding, cleared])
        factory.run_stage(run_id, "graph")
        state = factory.store.load(run_id)
        self.assertEqual(state["stages"]["graph"]["status"], "passed")
        data = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ][0]["data"]
        registered = {item["id"] for item in data["feedback_registry"]}
        for name in ("nodes", "edges"):
            self.assertLessEqual({item["id"] for item in data["artifact"][name]["items"]}, registered)

    def test_pending_graph_recheck_saved_with_the_older_cut_can_finish(self):
        graph = self._commit_over_cap_graph()
        older = {item["id"] for item in self._graph_registry(graph, older=True)}
        current = {item["id"] for item in self._graph_registry(graph)}
        dropped = min(older - current)
        finding = {
            "verdict": "PASS", "evidence": ["An edge needs another look."],
            "reason_code": "none", "feedback_ids": [dropped],
        }
        cleared = {
            "verdict": "PASS", "evidence": ["The edge matches the pinned import."],
            "reason_code": "none", "feedback_ids": [],
            "rechecked_feedback": [{
                "id": dropped, "disposition": "cleared",
                "evidence": "The edge matches the pinned import.",
            }],
        }
        contradictory = {**cleared, "feedback_ids": [dropped]}
        factory, agents, run_id = self._synthetic_graph_run([finding, contradictory, cleared])
        build = workflow._review_feedback_registry
        with patch.object(
            workflow, "_review_feedback_registry",
            side_effect=lambda *args, **_kwargs: build(*args),
        ):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "graph")
        pending = factory.store.pending_graph_recheck(factory.store.load(run_id))
        self.assertEqual(pending["ids"], [dropped])

        factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        self.assertEqual(state["stages"]["graph"]["status"], "passed")
        self.assertIsNone(factory.store.pending_graph_recheck(state))
        self.assertEqual(
            workflow._canonical_digest(review["feedback_registry"]), pending["registry_sha256"]
        )
        self.assertEqual(agents.calls[-1]["data"]["feedback_registry"], review["feedback_registry"])

    @stops_at_a_block
    def test_block_with_an_invalid_id_is_recorded_and_binds_the_retry_review(self):
        (self.repo_root / "src").mkdir()
        (self.repo_root / "src/index.html").write_text("<h1>Checkout</h1>\n", encoding="utf-8")
        self.git("add", "--", "src")
        self.git("commit", "-m", "add a file in a subdirectory")
        self.repo = Repository(self.repo_root)
        test = self

        class Agents(FixtureAgents):
            def __init__(self, edited, cited):
                super().__init__()
                self.scoped_source_path = edited
                self.cited = cited

            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                calls = [c for c in self.calls if (c["stage"], c["role"]) == (stage, role)]
                if stage == "implement" and role == "worker":
                    response["edits"][0]["content"] = f"<h1>Version {len(calls)}</h1>\n"
                if stage == "implement" and role == "reviewer" and len(calls) == 1:
                    response.update(verdict="BLOCK", reason_code="unsafe_edit", feedback_ids=self.cited)
                    test.assertTrue(agent_module._matches_schema(response, schema))
                return response, metadata

        unlisted, overlong = "src/other.py", "src/" + "deep/" * 20 + "page.html"
        for edited, cited, kept in (
            ("index.html", [unlisted], []),
            ("index.html", [overlong], []),
            ("index.html", [unlisted, "index.html", overlong], ["index.html"]),
            # The host issues no ID for an edited file whose path has a "/".
            ("src/index.html", ["src/index.html"], []),
        ):
            with self.subTest(edited=edited, cited=cited):
                agents = Agents(edited, cited)
                factory = Factory(self.repo, agents, recipe())
                run_id = factory.new_run()
                factory.run_stage(run_id, "analyze")
                factory.run_stage(run_id, "graph")
                factory.bind_issue(run_id, "example/project#7", self.fixture)
                self.triage_bound_issue(factory, run_id)
                factory.run_stage(run_id, "requirements")
                factory.run_stage(run_id, "spec")
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "implement")
                state = factory.store.load(run_id)
                entry = state["stages"]["implement"]["history"][-1]
                self.assertEqual(entry["status"], "blocked")
                self.assertEqual(entry["feedback_ids"], kept)
                self.assertEqual(entry["feedback_status"], "identified" if kept else "unidentified")
                self.assertNotIn(unlisted, json.dumps(state))
                factory.run_stage(
                    run_id,
                    "implement",
                    retry_reason=(
                        "review_feedback_applied" if kept else "independent_evidence_added"),
                )
                review = [
                    call for call in agents.calls
                    if (call["stage"], call["role"]) == ("implement", "reviewer")
                ][-1]
                self.assertEqual(
                    review["data"]["prior_block_obligation"],
                    {"reason_code": "unsafe_edit", "feedback_ids": kept})

    def test_graph_block_with_none_reason_and_known_id_stays_blocked_without_recheck(self):
        blocked = {
            "verdict": "BLOCK",
            "evidence": ["The pinned graph revision does not match the reviewed input."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        factory, agents, run_id = self._synthetic_graph_run([blocked])

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        graph_review_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(len(graph_review_calls), 1)
        self.assertEqual(state["stages"]["graph"]["status"], "blocked")
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["reason_code"], "other")
        self.assertEqual(review["feedback_ids"], ["graph_revision"])
        self.assertNotIn("graph_recheck", review)

    def test_graph_recheck_block_retains_unresolved_and_additional_registered_finding(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["The synthetic initial review contains a registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        followup = {
            "verdict": "BLOCK",
            "evidence": ["The graph revision concern remains unresolved."],
            "reason_code": "other",
            "feedback_ids": ["graph_revision", "file:index.html"],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "unresolved",
                    "evidence": "The reviewer cannot resolve the pinned revision comparison.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run([initial, followup])

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        registered_ids = {item["id"] for item in calls[0]["data"]["feedback_registry"]}
        self.assertIn("file:index.html", registered_ids)
        self.assertEqual(len(calls), 2)
        self.assertEqual(state["stages"]["graph"]["status"], "blocked")
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["feedback_ids"], ["graph_revision", "file:index.html"])
        self.assertEqual(review["graph_recheck"]["dispositions"][0]["disposition"], "unresolved")

    def test_graph_recheck_unknown_new_finding_is_terminal_unidentified_block(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        followup = {
            "verdict": "BLOCK",
            "evidence": ["A new finding cannot be resolved from the current registry."],
            "reason_code": "other",
            "feedback_ids": ["unregistered_fixture_finding"],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The graph revision is now confirmed to match.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run([initial, followup])

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(state["stages"]["graph"]["status"], "blocked")
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["reason_code"], "other")
        self.assertEqual(review["feedback_status"], "unidentified")
        self.assertEqual(review["feedback_ids"], [])
        self.assertEqual(review["graph_recheck"]["dispositions"][0]["disposition"], "cleared")
        self.assertEqual(len(calls), 2)

        with self.assertRaisesRegex(StateError, "same stage artifact was already blocked"):
            factory.run_stage(run_id, "graph", retry_reason="review_feedback_applied")
        self.assertEqual(
            len([
                call for call in agents.calls
                if call["stage"] == "graph" and call["role"] == "reviewer"
            ]),
            2,
        )

    def test_graph_recheck_mixed_unknown_preserves_registered_unresolved_id(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        followup = {
            "verdict": "BLOCK",
            "evidence": ["The registered concern remains unresolved."],
            "reason_code": "other",
            "feedback_ids": [
                "graph_revision", "unregistered_fixture_finding", "src/other.py", "x" * 65],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "unresolved",
                    "evidence": "The reviewer cannot resolve the graph revision concern.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run([initial, followup])

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(state["stages"]["graph"]["status"], "blocked")
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["feedback_ids"], ["graph_revision"])
        self.assertEqual(review["graph_recheck"]["dispositions"][0]["disposition"], "unresolved")
        self.assertEqual(len(calls), 2)

    def test_graph_recheck_block_with_unusable_answers_keeps_every_pending_id(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        row = {
            "id": "graph_revision",
            "disposition": "unresolved",
            "evidence": "The concern remains.",
        }
        block = {
            "verdict": "BLOCK",
            "evidence": ["The concern remains."],
            "reason_code": "other",
            "feedback_ids": ["graph_revision"],
            "rechecked_feedback": [row],
        }
        cases = {
            "only_invalid_ids": {**block, "feedback_ids": ["src/other.py", "x" * 65]},
            "required_id_omitted": {**block, "feedback_ids": ["file:index.html"]},
            "cleared_id_cited": {**block, "rechecked_feedback": [{**row, "disposition": "cleared"}]},
            "blank_answer": {**block, "rechecked_feedback": [{**row, "evidence": " "}]},
            "other_id_answered": {**block, "rechecked_feedback": [{**row, "id": "other"}]},
            "answers_missing": {k: v for k, v in block.items() if k != "rechecked_feedback"},
            "eleven_ids": {**block, "feedback_ids": [f"x{i}" for i in range(11)]},
        }
        for name, followup in cases.items():
            with self.subTest(case=name):
                factory, _agents, run_id = self._synthetic_graph_run([initial, followup])
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "graph")
                state = factory.store.load(run_id)
                review = state["reviews"]["graph"]
                self.assertEqual(review["feedback_status"], "identified")
                self.assertEqual(
                    review["feedback_ids"],
                    ["graph_revision"]
                    + (["file:index.html"] if name == "required_id_omitted" else []))
                self.assertEqual(
                    [row["disposition"] for row in review["graph_recheck"]["dispositions"]],
                    ["unresolved"])
                self.assertIsNone(factory.store.pending_graph_recheck(state))
                self.assertNotIn("src/other.py", json.dumps(state))

    def test_graph_recheck_rejects_initial_and_failed_session_reuse_until_fresh_retry(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        cleared = {
            "verdict": "PASS",
            "evidence": ["The new reviewer verifies the graph revision."],
            "reason_code": "none",
            "feedback_ids": [],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The graph revision matches the approved analysis.",
                }
            ],
        }
        failed_recheck = {
            "verdict": "PASS",
            "evidence": ["This recheck intentionally omits typed per-ID results."],
            "reason_code": "none",
            "feedback_ids": [],
        }

        scenarios = (
            (
                "reuse_initial_session",
                [
                    (initial, "synthetic-initial-review-a"),
                    (cleared, "synthetic-initial-review-a"),
                    (cleared, "synthetic-initial-review-a"),
                    (cleared, "synthetic-fresh-review-a"),
                ],
                ["synthetic-initial-review-a", "synthetic-initial-review-a"],
            ),
            (
                "reuse_failed_recheck_session",
                [
                    (initial, "synthetic-initial-review-b"),
                    (failed_recheck, "synthetic-failed-recheck-b"),
                    (cleared, "synthetic-failed-recheck-b"),
                    (cleared, "synthetic-fresh-review-b"),
                ],
                ["synthetic-initial-review-b", "synthetic-failed-recheck-b"],
            ),
        )
        for name, sequence, excluded_session_ids in scenarios:
            with self.subTest(case=name):
                factory, agents, run_id = self._synthetic_graph_run(sequence)
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "graph")
                failed_state = factory.store.load(run_id)
                failed_pending = failed_state["stages"]["graph"]["history"][0][
                    "graph_recheck_pending"
                ]
                excluded_hashes = set(failed_pending["excluded_session_sha256"])
                self.assertTrue(
                    {
                        hashlib.sha256(session_id.encode("utf-8")).hexdigest()
                        for session_id in excluded_session_ids
                    }.issubset(excluded_hashes)
                )
                for raw_session_id in excluded_session_ids:
                    self.assertNotIn(raw_session_id, json.dumps(failed_state))

                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "graph")
                second_failed_state = factory.store.load(run_id)
                self.assertEqual(
                    second_failed_state["stages"]["graph"]["history"][-1]["status"],
                    "failed",
                )

                result = factory.run_stage(run_id, "graph")
                state = factory.store.load(run_id)
                calls = [
                    call for call in agents.calls
                    if call["stage"] == "graph" and call["role"] == "reviewer"
                ]
                self.assertEqual(state["stages"]["graph"]["status"], "passed")
                self.assertEqual(len(calls), 4)
                self.assertEqual(result["revision"], state["revision"])
                self.assertEqual(
                    state["reviews"]["graph"]["graph_recheck"]["ids"], ["graph_revision"]
                )
                self.assertEqual(
                    state["reviews"]["graph"]["graph_recheck"]["reviewer_session_sha256"],
                    hashlib.sha256(calls[-1]["session_id"].encode("utf-8")).hexdigest(),
                )

    def test_graph_recheck_with_rejected_prior_block_resolution_excludes_its_session(self):
        resolved = {
            "reason_code": "other",
            "disposition": "resolved",
            "evidence": "The current artifact resolves the earlier graph concern.",
            "feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The graph revision now matches the approved analysis.",
                }
            ],
        }
        initial = {
            "verdict": "PASS",
            "evidence": ["A registered graph concern requires an independent check."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
            "prior_block_resolution": resolved,
        }
        cleared = {
            "verdict": "PASS",
            "evidence": ["The fresh reviewer verifies the graph revision."],
            "reason_code": "none",
            "feedback_ids": [],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The graph revision matches the approved analysis.",
                }
            ],
        }
        unresolved_prior = copy.deepcopy(cleared)
        unresolved_prior["prior_block_resolution"] = {
            **resolved,
            "disposition": "unresolved",
            "feedback": [{**resolved["feedback"][0], "disposition": "unresolved"}],
        }
        wire_error = AgentWireResponseContractError(
            "Codex response was not valid JSON",
            session_sha256=hashlib.sha256(b"synthetic-wire-recheck").hexdigest(),
        )
        cases = (
            ("rejected_resolution", (unresolved_prior, "synthetic-rejected-recheck"),
             hashlib.sha256(b"synthetic-rejected-recheck").hexdigest()),
            ("wire_failure", wire_error, wire_error.session_sha256),
        )
        obligation = {"reason_code": "other", "feedback_ids": ["graph_revision"]}
        for name, failing_recheck, failed_hash in cases:
            with self.subTest(case=name):
                factory, agents, run_id = self._synthetic_graph_run(
                    [(initial, "synthetic-initial-retry"), failing_recheck]
                )
                # A graph retry carries the earlier BLOCK as an obligation, so its
                # recheck uses the wrapped prior-block schema.
                with patch(
                    "factory.workflow._prior_block_obligation",
                    return_value=copy.deepcopy(obligation),
                ), self.assertRaises(StateError):
                    factory.run_stage(run_id, "graph")
                state = factory.store.load(run_id)
                calls = [
                    call for call in agents.calls
                    if call["stage"] == "graph" and call["role"] == "reviewer"
                ]
                self.assertEqual(len(calls), 2)
                self.assertIn(
                    "prior_block_resolution", calls[-1]["schema"]["properties"]
                )
                pending = state["stages"]["graph"]["history"][-1]["graph_recheck_pending"]
                self.assertIn(failed_hash, pending["excluded_session_sha256"])
                self.assertIn(
                    hashlib.sha256(b"synthetic-initial-retry").hexdigest(),
                    pending["excluded_session_sha256"],
                )

    def test_real_codex_adapter_wire_failures_persist_hashes_and_reject_reuse(self):
        valid_analyze = {
            "verdict": "PASS",
            "evidence": ["The synthetic pinned source audit is consistent."],
            "reason_code": "none",
            "feedback_ids": [],
        }
        initial_graph = {
            "verdict": "PASS",
            "evidence": ["A registered graph concern requires an independent check."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        typed_pass = {
            "verdict": "PASS",
            "evidence": ["The new reviewer confirms the graph revision."],
            "reason_code": "none",
            "feedback_ids": [],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The candidate graph revision equals the approved analysis revision.",
                }
            ],
        }
        cases = (
            ("invalid_json", b"{synthetic invalid JSON"),
            (
                "schema_mismatch",
                json.dumps({
                    "verdict": "PASS",
                    "evidence": ["Missing the required typed feedback array."],
                    "reason_code": "none",
                    "feedback_ids": [],
                }).encode("utf-8"),
            ),
        )
        fake_codex = self.root / "synthetic-bin" / "codex"
        fake_codex.parent.mkdir()
        fake_codex.write_text("synthetic adapter target; never executed\n", encoding="utf-8")

        for case_name, wire_failure in cases:
            with self.subTest(case=case_name):
                failed_session = f"synthetic-{case_name}-failed-recheck"
                initial_session = f"synthetic-{case_name}-initial-review"
                fresh_session = f"synthetic-{case_name}-fresh-review"
                script = [
                    (f"synthetic-{case_name}-analyze-review", json.dumps(valid_analyze).encode("utf-8")),
                    (initial_session, json.dumps(initial_graph).encode("utf-8")),
                    (failed_session, wire_failure),
                    (failed_session, json.dumps(typed_pass).encode("utf-8")),
                    (fresh_session, json.dumps(typed_pass).encode("utf-8")),
                ]
                call_sessions = []
                output_paths = []

                def synthetic_run_bounded(argv, **_kwargs):
                    if not script:
                        raise AssertionError("Unexpected Codex adapter call")
                    session_id, response_bytes = script.pop(0)
                    response_path = Path(argv[argv.index("-o") + 1])
                    self.assertFalse(response_path.is_symlink())
                    self.assertNotIn(self.repo.root, response_path.resolve().parents)
                    response_path.write_bytes(response_bytes)
                    output_paths.append(response_path)
                    call_sessions.append(session_id)
                    events = b"".join(
                        json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"
                        for event in (
                            {"type": "thread.started", "thread_id": session_id},
                            {"type": "turn.completed", "turn_id": "synthetic-turn"},
                        )
                    )
                    return 0, events, b""

                factory = Factory(self.repo, CodexAgents(allow_model_data=True), recipe())
                run_id = factory.new_run()
                with (
                    patch.dict(
                        os.environ,
                        {
                            "HOME": str(self.root),
                            "PATH": str(fake_codex.parent)
                            + os.pathsep
                            + os.environ.get("PATH", os.defpath),
                        },
                    ),
                    patch.object(agent_module.shutil, "which", return_value=str(fake_codex)),
                    patch.object(
                        agent_module,
                        "_probe_codex_runtime",
                        return_value={"version": "0.162.1", "version_source": "synthetic test"},
                    ),
                    patch.object(agent_module, "_run_bounded", side_effect=synthetic_run_bounded),
                ):
                    factory.run_stage(run_id, "analyze")
                    with self.assertRaises(StateError):
                        factory.run_stage(run_id, "graph")

                    first_failure = factory.store.load(run_id)
                    pending = first_failure["stages"]["graph"]["history"][0][
                        "graph_recheck_pending"
                    ]
                    expected_failed_hashes = {
                        hashlib.sha256(session.encode("utf-8")).hexdigest()
                        for session in (initial_session, failed_session)
                    }
                    self.assertTrue(expected_failed_hashes.issubset(
                        set(pending["excluded_session_sha256"])
                    ))
                    serialized_failure = json.dumps(first_failure, ensure_ascii=False)
                    self.assertNotIn(initial_session, serialized_failure)
                    self.assertNotIn(failed_session, serialized_failure)

                    with self.assertRaises(StateError):
                        factory.run_stage(run_id, "graph")
                    second_failure = factory.store.load(run_id)
                    self.assertEqual(
                        second_failure["stages"]["graph"]["history"][-1]["status"],
                        "failed",
                    )
                    self.assertIn(
                        hashlib.sha256(failed_session.encode("utf-8")).hexdigest(),
                        second_failure["stages"]["graph"]["history"][-1][
                            "graph_recheck_pending"
                        ]["excluded_session_sha256"],
                    )

                    factory.run_stage(run_id, "graph")
                    final_state = factory.store.load(run_id)
                    self.assertEqual(
                        [item["status"] for item in final_state["stages"]["graph"]["history"]],
                        ["failed", "failed", "passed"],
                    )
                    self.assertEqual(
                        final_state["reviews"]["graph"]["graph_recheck"][
                            "reviewer_session_sha256"
                        ],
                        hashlib.sha256(fresh_session.encode("utf-8")).hexdigest(),
                    )
                    self.assertEqual(script, [])
                    self.assertEqual(len(output_paths), 5)

    def test_failed_graph_recheck_persists_ids_for_explicit_typed_retry_and_replay_is_vetoed(self):
        marker = "SYNTHETIC_RECHECK_CONTRADICTION_bf27"
        initial = {
            "verdict": "PASS",
            "evidence": ["The initial review found a registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        contradictory_followup = {
            "verdict": "PASS",
            "evidence": [marker],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "A synthetic, contradictory response must not pass.",
                }
            ],
        }
        retry_block = {
            "verdict": "BLOCK",
            "evidence": ["The pinned revision still needs a fresh resolution."],
            "reason_code": "other",
            "feedback_ids": ["graph_revision"],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "confirmed",
                    "evidence": "The approved and candidate graph revisions remain different.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run(
            [initial, contradictory_followup, retry_block]
        )

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "graph")

        failed_state = factory.store.load(run_id)
        failed_history = failed_state["stages"]["graph"]["history"]
        self.assertEqual([item["status"] for item in failed_history], ["failed"])
        pending = failed_history[0]["graph_recheck_pending"]
        self.assertEqual(pending["ids"], ["graph_revision"])
        failed_graph_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(len(failed_graph_calls), 2)
        excluded = pending["excluded_session_sha256"]
        self.assertEqual(len(excluded), 2)
        self.assertEqual(
            set(excluded),
            {
                hashlib.sha256(call["session_id"].encode("utf-8")).hexdigest()
                for call in failed_graph_calls
            },
        )
        self.assertNotIn(marker, json.dumps(failed_state, ensure_ascii=False))

        with self.assertRaisesRegex(StateError, "blocked by review"):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        graph_review_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(len(graph_review_calls), 3)
        self.assertEqual(
            graph_review_calls[2]["data"]["recheck_feedback_ids"], ["graph_revision"]
        )
        self.assertEqual(
            graph_review_calls[2]["schema"]["properties"]["rechecked_feedback"]["items"]["properties"]["id"]["type"],
            "string",
        )
        self.assertIsNone(graph_review_calls[2]["data"]["prior_attempt_feedback"])
        self.assertEqual(state["stages"]["graph"]["status"], "blocked")
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["feedback_ids"], ["graph_revision"])
        self.assertEqual(review["graph_recheck"]["ids"], ["graph_revision"])
        self.assertEqual(
            review["graph_recheck"]["dispositions"][0]["disposition"], "confirmed"
        )
        self.assertIsNone(factory.store.pending_graph_recheck(state))

        with self.assertRaisesRegex(StateError, "same stage artifact was already blocked"):
            factory.run_stage(run_id, "graph", retry_reason="review_feedback_applied")
        self.assertEqual(
            len([
                call for call in agents.calls
                if call["stage"] == "graph" and call["role"] == "reviewer"
            ]),
            3,
        )

    def test_mixed_or_duplicate_graph_ids_fail_closed_and_keep_only_known_pending_ids(self):
        invalid_id_sets = (
            ["graph_revision", "unregistered_fixture_id"],
            ["graph_revision", "graph_revision"],
        )
        for index, feedback_ids in enumerate(invalid_id_sets):
            with self.subTest(feedback_ids=feedback_ids):
                initial = {
                    "verdict": "PASS",
                    "evidence": ["Synthetic invalid feedback set."],
                    "reason_code": "none",
                    "feedback_ids": feedback_ids,
                }
                factory, agents, run_id = self._synthetic_graph_run([initial])
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "graph")
                state = factory.store.load(run_id)
                history = state["stages"]["graph"]["history"]
                graph_review_calls = [
                    call for call in agents.calls
                    if call["stage"] == "graph" and call["role"] == "reviewer"
                ]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["status"], "failed")
                self.assertEqual(len(graph_review_calls), 1)
                self.assertEqual(history[0]["graph_recheck_pending"]["ids"], ["graph_revision"])
                self.assertNotIn("graph_recheck", state.get("reviews", {}).get("graph", {}))

    def test_missing_blank_unresolved_or_repeated_graph_recheck_fails_closed(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        valid_entry = {
            "id": "graph_revision",
            "disposition": "cleared",
            "evidence": "The pinned graph revision matches the approved analysis.",
        }
        cases = (
            ("missing", {
                "verdict": "PASS", "evidence": ["No typed result."],
                "reason_code": "none", "feedback_ids": [],
            }),
            ("blank", {
                "verdict": "PASS", "evidence": ["Blank per-ID evidence."],
                "reason_code": "none", "feedback_ids": [],
                "rechecked_feedback": [{**valid_entry, "evidence": "   "}],
            }),
            ("unresolved", {
                "verdict": "PASS", "evidence": ["Unresolved issue cannot pass."],
                "reason_code": "none", "feedback_ids": [],
                "rechecked_feedback": [{**valid_entry, "disposition": "unresolved"}],
            }),
            ("repeated_contradiction", {
                "verdict": "PASS", "evidence": ["The response repeats the contradiction."],
                "reason_code": "none", "feedback_ids": ["graph_revision"],
                "rechecked_feedback": [valid_entry],
            }),
        )
        for name, followup in cases:
            with self.subTest(case=name):
                factory, agents, run_id = self._synthetic_graph_run([initial, followup])
                try:
                    factory.run_stage(run_id, "graph")
                except StateError:
                    pass
                else:
                    self.fail(f"{name} graph recheck incorrectly passed")
                state = factory.store.load(run_id)
                self.assertIn(state["stages"]["graph"]["status"], {"failed", "blocked"})
                self.assertNotEqual(state["stages"]["graph"]["status"], "passed")
                self.assertEqual(
                    len([
                        call for call in agents.calls
                        if call["stage"] == "graph" and call["role"] == "reviewer"
                    ]),
                    2,
                )

    def test_graph_recheck_timeout_does_not_autoretry_the_stage(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        factory, agents, run_id = self._synthetic_graph_run(
            [initial, AgentTimeoutError("synthetic graph recheck timeout")]
        )

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        graph_calls = [
            call for call in agents.calls if call["stage"] == "graph" and call["role"] == "reviewer"
        ]
        self.assertEqual(len(graph_calls), 2)
        self.assertEqual(state["stages"]["graph"]["attempts"], 1)
        self.assertEqual(len(state["stages"]["graph"]["history"]), 1)
        self.assertEqual(
            state["stages"]["graph"]["history"][0]["graph_recheck_pending"]["ids"],
            ["graph_revision"],
        )

    def test_graph_recheck_does_not_override_a_failed_deterministic_check(self):
        initial = {
            "verdict": "PASS",
            "evidence": ["Synthetic registered concern."],
            "reason_code": "none",
            "feedback_ids": ["graph_revision"],
        }
        cleared = {
            "verdict": "PASS",
            "evidence": ["The typed review clears the registered concern."],
            "reason_code": "none",
            "feedback_ids": [],
            "rechecked_feedback": [
                {
                    "id": "graph_revision",
                    "disposition": "cleared",
                    "evidence": "The pinned graph revision matches the approved analysis.",
                }
            ],
        }
        factory, agents, run_id = self._synthetic_graph_run([initial, cleared])
        original_stage_checks = factory._stage_checks

        def fail_separate_deterministic_check(stage, artifact, state):
            if stage == "graph":
                return original_stage_checks(stage, artifact, state) + [{
                    "id": "test:fixture",
                    "passed": False,
                    "detail": "Synthetic deterministic veto.",
                }]
            return original_stage_checks(stage, artifact, state)

        with patch.object(factory, "_stage_checks", side_effect=fail_separate_deterministic_check):
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.run_stage(run_id, "graph")

        state = factory.store.load(run_id)
        review = state["reviews"]["graph"]
        self.assertEqual(review["verdict"], "BLOCK")
        self.assertEqual(review["checks_verdict"], "BLOCK")
        self.assertEqual(review["feedback_ids"], ["test:fixture"])


if __name__ == "__main__":
    unittest.main()
