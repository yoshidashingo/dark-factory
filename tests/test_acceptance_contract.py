import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory import self_host, sources
from factory import issue_intake
from factory.agents import AgentError
from factory.preview import PreviewError, normalize_recipe
from factory.state import STAGES
from factory.workflow import Factory


_ARGV_CANARY = "operator-private-argv-canary-45f87"
_PUBLIC_CONTRACT = {
    "path": "fixtures/evaluation.json",
    "expected_format": "JSON object with prompt and kind: negative",
    "properties": ["prompt", "kind", "operator-new-property-74"],
}
_LEGACY_DIGEST = "406e53d2da7a8a09488cbb71eb9b5f4b14312bd0f9089a2caf55c902a1fecb32"


def recipe(*, contract=True):
    check = {
        "id": "operator-contract-check",
        "category": "acceptance",
        "description": "Check the configured public acceptance contract.",
        "argv": ["python3", "-I", "-c", _ARGV_CANARY],
    }
    if contract:
        check["acceptance_contract"] = copy.deepcopy(_PUBLIC_CONTRACT)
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
        "checks": [check],
    }


class AcceptanceContractNormalizationTests(unittest.TestCase):
    def test_arbitrary_bounded_operator_property_ids_are_accepted(self):
        value = recipe()
        value["checks"][0]["acceptance_contract"]["properties"].append(
            "new-operator-property.with_suffix"
        )
        normalized = normalize_recipe(value)
        self.assertEqual(
            normalized["checks"][0]["acceptance_contract"]["properties"][-1],
            "new-operator-property.with_suffix",
        )

    def test_legacy_normalized_bytes_and_digest_remain_unchanged(self):
        value = recipe(contract=False)
        normalized = normalize_recipe(value)
        self.assertNotIn("acceptance_contract", normalized["checks"][0])
        self.assertEqual(
            self_host.recipe_digest(value),
            _LEGACY_DIGEST,
        )

        explicit_null = copy.deepcopy(value)
        explicit_null["checks"][0]["acceptance_contract"] = None
        normalized_null = normalize_recipe(explicit_null)
        self.assertNotIn("acceptance_contract", normalized_null["checks"][0])
        self.assertEqual(self_host.recipe_digest(explicit_null), _LEGACY_DIGEST)

    def test_contract_rejects_malformed_or_private_fields_in_isolated_fixtures(self):
        cases = (
            ("extra private field", lambda c: c.update({"argv": ["true"]})),
            ("absolute path", lambda c: c.update(path="/fixtures/evaluation.json")),
            ("parent traversal", lambda c: c.update(path="fixtures/../evaluation.json")),
            ("backslash path", lambda c: c.update(path="fixtures\\evaluation.json")),
            ("sensitive path", lambda c: c.update(path=".env.example")),
            ("credential directory", lambda c: c.update(path="secrets/evaluation.json")),
            ("reserved Windows path", lambda c: c.update(path="CON/evaluation.json")),
            ("shell-like path", lambda c: c.update(path="fixtures/eval;echo.json")),
            ("control in path", lambda c: c.update(path="fixtures/eval\u0001.json")),
            ("overlong path component", lambda c: c.update(path="a" * 256 + ".json")),
            ("shell-like format", lambda c: c.update(expected_format="JSON; echo injected")),
            ("control in format", lambda c: c.update(expected_format="JSON\nobject")),
            (
                "credential-shaped format",
                lambda c: c.update(expected_format="JSON password: fake-credential-value"),
            ),
            ("missing contract field", lambda c: c.pop("properties")),
            ("empty properties", lambda c: c.update(properties=[])),
            ("too many properties", lambda c: c.update(properties=[f"property-{i}" for i in range(33)])),
            ("empty property ID", lambda c: c.update(properties=[""])),
            ("control in property ID", lambda c: c.update(properties=["valid\u0001id"])),
            ("overlong property ID", lambda c: c.update(properties=["a" * 65])),
            ("shell-like property ID", lambda c: c.update(properties=["field;echo"])),
            ("duplicate property IDs", lambda c: c.update(properties=["prompt", "prompt"])),
        )
        base = recipe()
        for label, mutate in cases:
            fixture = copy.deepcopy(base)
            mutate(fixture["checks"][0]["acceptance_contract"])
            with self.subTest(case=label), self.assertRaises(PreviewError):
                normalize_recipe(fixture)

    def test_contract_is_rejected_on_non_acceptance_checks(self):
        value = recipe()
        value["checks"][0]["category"] = "static"
        with self.assertRaises(PreviewError):
            normalize_recipe(value)


class _CapturingAgents:
    def __init__(self, *, mutate_spec_projection=False, add_candidate_contract=False):
        self.calls = []
        self.sequence = 0
        self.mutate_spec_projection = mutate_spec_projection
        self.add_candidate_contract = add_candidate_contract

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
        if self.mutate_spec_projection and stage == "spec" and role == "worker":
            item = data["configured_acceptance_checks"][0]
            item["id"] = "candidate-changed-id"
            item["acceptance_contract"]["properties"][0] = "candidate-changed-property"
        metadata = {"session_id": f"acceptance-contract-session-{self.sequence}"}
        if role == "reviewer":
            response = {
                "verdict": "PASS",
                "evidence": ["AC-001"],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return (
                response,
                metadata,
            )
        if stage == "spec":
            result = {
                "summary": "The configured output meets the public contract.",
                "criteria": [
                    {
                        "id": "AC-001",
                        "requirement_id": "REQ-001",
                        "given": "The operator evaluation fixture is available.",
                        "when": "The configured acceptance check evaluates the output.",
                        "then": "The public prompt and kind properties have the specified format.",
                        "check_ids": ["operator-contract-check"],
                    }
                ],
                "lean": {
                    "decision": "not_applicable",
                    "property": "No nontrivial state invariant is introduced.",
                    "rationale": "This fixture change has no proof-relevant state transition.",
                    "scope": "The public acceptance contract projection.",
                },
            }
            if self.add_candidate_contract:
                result["acceptance_contract"] = copy.deepcopy(_PUBLIC_CONTRACT)
            return result, metadata
        if stage == "implement":
            return (
                {
                    "summary": "Update the fixture heading.",
                    "edits": [{"path": "index.html", "content": "<h1>Updated</h1>\n"}],
                },
                metadata,
            )
        raise AssertionError(f"Unexpected model call: {stage} {role}")


class _ApprovedIssueIntakeAgents:
    """Separate synthetic worker and reviewer for the stage-entry trust gate."""

    def respond(self, stage, role, _instructions, _data, _schema):
        if stage != "issue_triage":
            raise AssertionError(f"Unexpected intake call: {stage} {role}")
        if role == "worker":
            response = {
                "decision": "adopt",
                "rationale": "The synthetic fixture issue is in scope.",
                "reasons": ["synthetic fixture evidence"],
                "dependencies": [],
                "estimate_minutes": 10,
                "reconsideration": "Revisit if the fixture changes.",
            }
            return response, {"session_id": "acceptance-contract-intake-worker"}
        if role == "reviewer":
            response = {
                "verdict": "PASS",
                "decision": "adopt",
                "rationale": "The independent synthetic review supports adoption.",
            }
            return response, {"session_id": "acceptance-contract-intake-reviewer"}
        raise AssertionError(f"Unexpected intake role: {role}")


class AcceptanceContractWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        (self.repo_root / "index.html").write_text("<h1>Original</h1>\n", encoding="utf-8")
        (self.repo_root / "README.md").write_text("Local workflow fixture.\n", encoding="utf-8")
        self.git("add", "index.html", "README.md")
        self.git("commit", "-m", "initial fixture")
        self.repo = sources.Repository(self.repo_root)
        self.analysis = sources.analyze(self.repo, self.repo.revision)
        self.issue = {
            "number": 53,
            "title": "Expose the acceptance contract",
            "body": "A fixture issue for the local workflow test.",
            "state": "OPEN",
            "url": "https://github.com/example/project/issues/53",
            "repository": "example/project",
        }
        self.requirements = {
            "summary": "Expose the operator-defined acceptance format.",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "The contract is visible to implementation and review.",
                    "source": "issue",
                    "evidence_paths": [],
                }
            ],
            "open_questions": [],
        }

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def make_state(self):
        stages = {stage: {"artifact": None, "attempts": 1} for stage in STAGES}
        stages["analyze"]["artifact"] = self.analysis
        graph = sources.build_graph(self.analysis)
        graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        stages["graph"]["artifact"] = graph
        stages["requirements"]["artifact"] = self.requirements
        return {
            "revision": self.repo.revision,
            "issue": self.issue,
            "issue_sha256": issue_intake.canonical_sha256(self.issue),
            "stages": stages,
            "reviews": {},
            "evidence": [],
        }

    def run_model_consumers(self, *, include_contract=True, agents=None):
        agent = agents or _CapturingAgents()
        factory = Factory(self.repo, agent, recipe(contract=include_contract))
        # Bind a real synthetic run and independently reviewed ADOPT so every
        # private stage helper exercises the current issue-input trust gate.
        intake_factory = Factory(self.repo, _ApprovedIssueIntakeAgents())
        run_id = intake_factory.new_run()
        intake_factory.store.bind_issue(run_id, self.issue)
        decision = intake_factory.triage_issue_intake(run_id)
        self.assertEqual(
            (decision["decision"], decision["status"], decision["review_verdict"]),
            ("adopt", "reviewed", "PASS"),
        )
        # A saved state always names its run; the review looks up that run's premise sessions.
        state = {**self.make_state(), "run_id": run_id}
        spec = factory._spec(state, run_id=run_id)
        state["stages"]["spec"]["artifact"] = spec
        factory._review("spec", spec, state, run_id)
        implementation = factory._implement(state, run_id)
        state["stages"]["implement"]["artifact"] = implementation
        factory._review("implement", implementation, state, run_id)
        return factory, state, agent

    def test_all_four_model_consumers_receive_only_fresh_public_contract_projection(self):
        agents = _CapturingAgents(mutate_spec_projection=True)
        factory, _state, agents = self.run_model_consumers(agents=agents)
        expected = [
            {
                "id": "operator-contract-check",
                "description": "Check the configured public acceptance contract.",
                "acceptance_contract": copy.deepcopy(_PUBLIC_CONTRACT),
            }
        ]
        projections = (
            next(c for c in agents.calls if c["stage"] == "spec" and c["role"] == "worker")["data"][
                "configured_acceptance_checks"
            ],
            next(c for c in agents.calls if c["stage"] == "spec" and c["role"] == "reviewer")["data"][
                "prerequisites"
            ]["configured_acceptance_checks"],
            next(c for c in agents.calls if c["stage"] == "implement" and c["role"] == "worker")["data"][
                "configured_acceptance_checks"
            ],
            next(c for c in agents.calls if c["stage"] == "implement" and c["role"] == "reviewer")["data"][
                "prerequisites"
            ]["configured_acceptance_checks"],
        )
        for projection in projections:
            self.assertEqual(projection, expected)
            self.assertEqual(set(projection[0]), {"id", "description", "acceptance_contract"})
            self.assertNotIn("argv", projection[0])

        payloads = json.dumps([call["data"] for call in agents.calls], ensure_ascii=False)
        self.assertNotIn(_ARGV_CANARY, payloads)
        self.assertNotIn("candidate-changed-id", payloads)
        self.assertEqual(
            factory.recipe["checks"][0]["acceptance_contract"],
            _PUBLIC_CONTRACT,
        )

    def test_legacy_checks_are_explicitly_null_for_worker_and_reviewer(self):
        _factory, _state, agents = self.run_model_consumers(include_contract=False)
        expected = [
            {
                "id": "operator-contract-check",
                "description": "Check the configured public acceptance contract.",
                "acceptance_contract": None,
            }
        ]
        for call in agents.calls:
            if call["stage"] == "spec" and call["role"] == "worker":
                self.assertEqual(call["data"]["configured_acceptance_checks"], expected)
            elif call["stage"] == "spec" and call["role"] == "reviewer":
                self.assertEqual(
                    call["data"]["prerequisites"]["configured_acceptance_checks"], expected
                )
            elif call["stage"] == "implement" and call["role"] == "worker":
                self.assertEqual(call["data"]["configured_acceptance_checks"], expected)
            elif call["stage"] == "implement" and call["role"] == "reviewer":
                self.assertEqual(
                    call["data"]["prerequisites"]["configured_acceptance_checks"], expected
                )

    def test_candidate_response_cannot_replace_operator_contract(self):
        agents = _CapturingAgents(add_candidate_contract=True)
        factory = Factory(self.repo, agents, recipe())
        intake_factory = Factory(self.repo, _ApprovedIssueIntakeAgents())
        run_id = intake_factory.new_run()
        intake_factory.store.bind_issue(run_id, self.issue)
        decision = intake_factory.triage_issue_intake(run_id)
        self.assertEqual(
            (decision["decision"], decision["status"], decision["review_verdict"]),
            ("adopt", "reviewed", "PASS"),
        )
        with self.assertRaises(AgentError):
            factory._spec(self.make_state(), run_id=run_id)
        self.assertEqual(factory.recipe["checks"][0]["acceptance_contract"], _PUBLIC_CONTRACT)


if __name__ == "__main__":
    unittest.main()
