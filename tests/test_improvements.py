import ast
import io
import json
import random
import shutil
import sqlite3
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_workflow
from factory import domain_knowledge, evidence_learning, improvements, retrospective
from factory.sources import Repository
from factory.state import StateError
from test_interventions import CorrectedRequirementAgents, dispatch, fixture, refuse
from test_workflow import stops_at_a_block


class ImprovementTests(unittest.TestCase):
    def setUp(self):
        self.base = fixture(self, test_workflow.WorkflowTests)
        self.git("config", "remote.origin.url", "https://github.com/example/project.git")
        self.store = self.base.factory.store

    def git(self, *args):
        return self.base.git_text(*args)

    @property
    def repo(self):
        return Repository(self.base.repo_root)

    def commit(self, path, text):
        (self.base.repo_root / path).write_text(text, encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-m", "change " + path)

    def run_until(self, last, agents=None):
        """Run one ordinary workflow on the current HEAD and return its factory and ID."""
        agents = agents or test_workflow.FixtureAgents()
        factory = self.base.factory = test_workflow.Factory(self.repo, agents, test_workflow.recipe())
        run_id = factory.new_run()
        self.base.run_before_issue(run_id)
        factory.bind_issue(run_id, "example/project#7", self.base.fixture)
        self.base.triage_bound_issue(factory, run_id)
        stages = ("requirements", "spec", "implement", "preview", "verify", "report")
        for stage in stages[:stages.index(last) + 1]:
            factory.run_stage(run_id, stage)
        return factory, run_id

    def blocked_run(self):
        """A stopped run with a saved retrospective, as the source of a candidate."""
        factory, run_id = self.run_until("requirements", test_workflow.FixtureAgents(block_once={"spec"}))
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec")
        identifier, _created = retrospective.save(self.store, retrospective.build(self.store, run_id))
        return {"run_id": run_id, "stage": "spec", "attempt": 1, "retrospective_id": identifier}

    def addition_payload(self, source=None, **changes):
        return {"kind": "test_addition", "source": source or self.source,
                "target": {"paths": ["README.md"], "change_paths": ["index.html"]},
                "change": "Add the exact deadline to the pinned cases.",
                "reproduction": "Submit one application at the deadline.",
                "expected_result": "The application is refused.", **changes}

    def propose(self, payload):
        return improvements.propose(self.repo, self.store, payload)["candidate_id"]

    def decide(self, identifier, decision, reason="Reviewed by the team.", confirm=lambda *_: None):
        return improvements.decide(self.repo, self.store, identifier, decision, reason, confirm)

    def apply(self, identifier, confirm=lambda *_: None, **result):
        return improvements.apply_result(self.repo, self.store, identifier, confirm, **result)

    def view(self, identifier):
        return improvements._view(self.repo, self.store, identifier)

    def refused(self, call, *args, **kwargs):
        with self.assertRaises(improvements.ImprovementError) as caught:
            call(*args, **kwargs)
        return caught.exception.reason_code

    def cli(self, action, *args, confirm=lambda *_: None, payload=None):
        stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
        return dispatch(["improvement", action, "--repo", str(self.base.repo_root), *args], confirm, stdin=stdin)

    def knowledge(self, text, line, *, withdraw=(), quote=None):
        """Save one approved, committed version of a rule through the ordinary approval."""
        payload = {"entries": [{"id": "hours", "label": "Opening hours", "context": "sales", "kind": "rule",
                                "text": text, "withdraw_sources": list(withdraw),
                                "evidence": {"path": "rules.md", "start": line, "end": line, "quote": quote or text}}],
                   "edges": []}
        digest = domain_knowledge.run(self.repo, "propose", payload)["approval_digest"]
        domain_knowledge.run(self.repo, "apply", payload, digest, confirm=lambda *_: None)
        self.git("commit", "-m", "knowledge")
        return digest

    def knowledge_candidate(self):
        self.commit("rules.md", "Open on weekdays.\n")
        self.knowledge("Open on weekdays.", 1)
        self.commit("hours.md", "Material for the corrected scope.\n")
        self.source = self.blocked_run()
        return self.addition_payload(kind="knowledge_correction",
                                 target={"knowledge_id": "hours", "source_paths": ["rules.md"]},
                                 change="Limit the rule to the shop.",
                                 reproduction="Ask for the online shop on a Sunday.",
                                 expected_result="The rule does not apply.")

    def test_each_kind_shows_its_evidence_scope_version_and_decision(self):
        payload = self.knowledge_candidate()
        attempt = self.store.load(self.source["run_id"])["stages"]["spec"]["history"][0]
        for payload in (payload, self.addition_payload()):
            with self.subTest(payload["kind"]):
                code, saved, stderr = self.cli("propose", payload=payload)
                self.assertEqual((code, saved["state"]), (0, "proposed"), stderr)
                identifier = saved["candidate_id"]
                for decision, state in (("hold", "held"), ("reject", "rejected"), ("adopt", "adopted")):
                    shown = []
                    code, value, stderr = self.cli("decide", "--candidate", identifier, "--decision", decision,
                                                   "--reason", f"Reason for {decision}.",
                                                   confirm=lambda *args: shown.append(args))
                    self.assertEqual((code, value["state"]), (0, state), stderr)
                    self.assertIn(payload["reproduction"], shown[0][1])
                value = self.cli("show", "--candidate", identifier)[1]
                self.assertEqual([item["reason"] for item in value["history"]],
                                 ["Reason for hold.", "Reason for reject.", "Reason for adopt."])
                source = value["candidate"]["source"]
                self.assertEqual({key: source[key] for key in self.source}, self.source)
                self.assertEqual(source["review_sha256"], attempt["review_sha256"])
                self.assertEqual(value["registered_revision"], self.repo.revision)
                target = value["candidate"]["target"]
                if payload["kind"] == "test_addition":
                    self.assertEqual(target["change_paths"], {"index.html": self.git("rev-parse", "HEAD:index.html")})
                else:
                    self.assertEqual((target["context"], target["source_paths"]),
                                     ("sales", {"rules.md": self.git("rev-parse", "HEAD:rules.md")}))

    @stops_at_a_block
    def test_missing_or_unresolved_evidence_cannot_be_registered_or_adopted(self):
        self.source = self.blocked_run()
        for source, reason in (
            (None, "evidence_reference_missing"),
            ({"run_id": self.source["run_id"]}, "evidence_reference_missing"),
            ({**self.source, "attempt": 2}, "evidence_not_found"),
            ({**self.source, "run_id": "f" * 32}, "evidence_not_found"),
            ({**self.source, "retrospective_id": "f" * 64}, "evidence_not_found"),
        ):
            with self.subTest(reason):
                self.assertEqual(self.refused(self.propose, {**self.addition_payload(), "source": source}), reason)
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "adopt")
        (self.store.state_dir / "retrospectives.sqlite3").unlink()
        self.assertEqual(self.view(identifier)["state"], "adopted_but_out_of_date")
        self.assertEqual(self.refused(self.decide, identifier, "adopt"), "evidence_not_found")
        self.assertEqual(self.refused(self.apply, identifier, run_id="a" * 32), "evidence_not_found")
        self.assertEqual(self.decide(identifier, "hold")["state"], "held")

    def test_changed_evidence_holds_an_old_adoption(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "adopt")
        with closing(self.store._connect(self.source["run_id"])) as db, db:
            state = json.loads(db.execute("SELECT payload FROM state").fetchone()[0])
            state["stages"]["spec"]["history"][0]["finished_at_ms"] += 1
            db.execute("UPDATE state SET payload=?", (json.dumps(state),))
        self.assertEqual(self.view(identifier)["problems"], ["evidence_changed"])
        self.assertEqual(self.refused(self.apply, identifier, run_id="a" * 32), "evidence_changed")

    def test_candidates_never_change_what_a_run_reads(self):
        self.commit("rules.md", "Open on weekdays.\n")
        self.knowledge("Open on weekdays.", 1)

        def observe():
            agents = test_workflow.FixtureAgents()
            numbers = random.Random(116)
            with patch("uuid.uuid4", lambda: uuid.UUID(int=numbers.getrandbits(128), version=4)):
                factory, run_id = self.run_until("report", agents)
            calls = json.dumps([[call[key] for key in ("stage", "role", "instructions", "data", "schema")]
                                for call in agents.calls], sort_keys=True)
            state = factory.store.load(run_id)
            return ([(call["stage"], call["role"]) for call in agents.calls], self.normal(calls, state),
                    domain_knowledge.current(self.repo),
                    state["stages"]["preview"]["artifact"]["recipe"],
                    [item["id"] for item in state["stages"]["verify"]["artifact"]["checks"]],
                    evidence_learning._active_policy(evidence_learning.DEFAULT_POLICY_DIR, self.repo.root))

        self.source = self.blocked_run()
        # Both runs start from the same files and get the same run ID.
        root, saved = self.base.repo_root, self.base.root / "saved"
        shutil.copytree(root, saved, symlinks=True)
        before, tree = observe(), self.git("status", "--porcelain")
        shutil.rmtree(root)
        shutil.rmtree(self.base.root / "persistent-snapshots")
        shutil.copytree(saved, root, symlinks=True)
        for number, decision in enumerate((None, "hold", "reject", "adopt")):
            identifier = self.propose(self.addition_payload(change=f"CANDIDATE-MARKER {number}"))
            if decision:
                self.decide(identifier, decision)
        after = observe()
        self.assertEqual(after, before)
        self.assertNotIn("CANDIDATE-MARKER", after[1])
        self.assertEqual(self.git("status", "--porcelain"), tree)
        self.assertEqual(self.view(identifier)["state"], "adopted")

    def normal(self, calls, state):
        """Replace the digests that contain a time, which differ between any two runs."""
        pinned = state["stages"]["preview"]["artifact"]
        timed = [state["stages"][name][key] for name in ("preview", "verify", "report")
                 for key in ("artifact_sha256", "review_sha256")]
        for index, value in enumerate((pinned["commit"], pinned["snapshot_path"], *timed)):
            calls = calls.replace(value, f"<{index}>")
        return calls

    def test_only_the_command_line_reaches_the_candidate_store(self):
        package = Path(improvements.__file__).parent
        users = {path.name for path in package.glob("*.py") for node in ast.walk(ast.parse(path.read_text("utf-8")))
                 if isinstance(node, (ast.Import, ast.ImportFrom))
                 and any("improvements" in name for name in
                         (getattr(node, "module", None) or "", *(alias.name for alias in node.names)))}
        self.assertEqual(users, {"cli.py"})

    def test_same_content_is_one_candidate_and_any_change_needs_a_new_decision(self):
        self.source = self.blocked_run()
        payload = self.addition_payload()
        identifier = self.propose(payload)
        self.decide(identifier, "adopt")
        again = improvements.propose(self.repo, self.store, payload)
        self.assertEqual((again["candidate_id"], again["created"], again["state"]), (identifier, False, "adopted"))
        others = [self.addition_payload(change="Add another case."),
                  self.addition_payload(target={"paths": ["index.html"], "change_paths": ["README.md"]})]
        ids = [self.propose(item) for item in others]
        self.commit("index.html", "<h1>New base</h1>\n")
        ids.append(self.propose(payload))
        self.assertEqual(len({identifier, *ids}), 4)
        self.assertEqual({self.view(item)["state"] for item in ids}, {"proposed"})

    def test_decision_does_not_carry_over_to_another_repository(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "adopt")
        self.git("config", "remote.origin.url", "https://github.com/example/other.git")
        reason = "candidate_belongs_to_another_repository"
        self.assertEqual(self.refused(self.decide, identifier, "hold"), reason)
        self.assertEqual(self.refused(self.apply, identifier, run_id="a" * 32), reason)
        self.assertEqual(self.view(identifier)["state"], "adopted_but_out_of_date")

    def test_target_change_holds_an_old_adoption(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "adopt")
        self.commit("README.md", "The covered behavior changed.\n")
        value = self.view(identifier)
        self.assertEqual((value["state"], value["problems"]), ("adopted_target_changed", ["target_version_changed"]))
        self.assertIn("register it again", value["next_step"])
        self.assertEqual(self.refused(self.decide, identifier, "adopt"), "target_version_changed")
        _factory, run_id = self.run_until("report")
        self.git("merge", "--no-edit", f"factory/{run_id}")
        self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), "target_version_changed")
        self.assertNotIn("applied", [item["type"] for item in self.view(identifier)["history"]])

    def test_test_addition_is_applied_only_with_a_verified_run_in_head(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        _factory, early = self.run_until("report")
        self.assertEqual(self.refused(self.apply, identifier, run_id=early), "candidate_is_not_adopted")
        for decision in ("hold", "reject"):
            self.decide(identifier, decision)
            self.assertEqual(self.refused(self.apply, identifier, run_id=early), "candidate_is_not_adopted")
        self.decide(identifier, "adopt")
        self.assertEqual(self.refused(self.apply, identifier, run_id=early), "change_began_before_adoption")
        self.assertEqual(self.refused(self.apply, identifier, run_id=self.source["run_id"]),
                         "run_is_not_verified_and_approved")
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval="a" * 64), "wrong_kind_of_result")
        factory, run_id = self.run_until("report")
        self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), "change_is_not_in_head")
        self.git("merge", "--no-edit", f"factory/{run_id}")
        value = self.view(identifier)
        self.assertEqual(value["state"], "adopted_target_changed")
        self.assertIn("factory improvement applied", value["next_step"])
        self.store.require_operator_approval(run_id, "verify")
        self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), "run_is_not_verified_and_approved")
        self.store.approve_stage(run_id, "verify")

        with patch.object(improvements, "_append", side_effect=sqlite3.OperationalError("disk full")):
            code, _value, stderr = self.cli("applied", "--candidate", identifier, "--run", run_id)
        self.assertEqual(code, 1, stderr)
        self.assertEqual([item["type"] for item in self.view(identifier)["history"]], ["decision"] * 3)

        shown = []
        code, _value, stderr = self.cli("applied", "--candidate", identifier, "--run", run_id, confirm=refuse)
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "human_confirmation_required"))
        self.assertEqual(self.refused(self.apply, identifier, lambda *_: self.commit("notes.md", "Moved on.\n"),
                                      run_id=run_id),
                         "candidate_changed_during_confirmation")
        code, value, stderr = self.cli("applied", "--candidate", identifier, "--run", run_id,
                                       confirm=lambda *args: shown.append(args[1]))
        for part in (self.addition_payload()["change"], run_id, self.git("rev-parse", f"factory/{run_id}"),
                     "did not compare the change with the proposal"):
            self.assertIn(part, shown[0])
        self.assertEqual(value["history"][-1]["match_with_proposal"], "confirmed_by_person")
        self.assertEqual((code, value["state"], value["problems"]), (0, "applied", []), stderr)
        result, state = value["history"][-1]["result"], factory.store.load(run_id)
        self.assertEqual(result["commit"], self.git("rev-parse", f"factory/{run_id}"))
        self.assertEqual(result["changed_paths"], {"index.html": self.git("rev-parse", "HEAD:index.html")})
        self.assertEqual(result["verify_review_sha256"], state["stages"]["verify"]["review_sha256"])
        self.assertIn("review-heading", result["passed_checks"])
        self.assertEqual(value["history"][-1]["decision_sha256"],
                         retrospective.interventions.digest(value["history"][-2]))
        self.assertEqual(self.refused(self.decide, identifier, "reject"), "already_applied")
        self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), "already_applied")

    @stops_at_a_block
    def test_an_implementation_attempt_before_the_adoption_is_not_its_result(self):
        class ChangedAgents(test_workflow.FixtureAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "implement" and role == "worker" and "implement" in self.blocked:
                    response["edits"][0]["content"] = "<h1>Checkout review, changed</h1>\n"
                return response, metadata

        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        factory, early = self.run_until("spec", ChangedAgents(block_once={"implement"}))
        with self.assertRaises(StateError):
            factory.run_stage(early, "implement")
        self.decide(identifier, "adopt")
        factory.run_stage(early, "implement", retry_reason="review_feedback_applied")
        for stage in ("preview", "verify", "report"):
            factory.run_stage(early, stage)
        self.assertEqual(self.refused(self.apply, identifier, run_id=early), "change_began_before_adoption")

        def recovered_from(source):
            digest = "sha256:" + "a" * 64
            return self.store.create(self.repo.revision, recovery={
                "from_run": source, "classification": "candidate_revision_required",
                "reason_code": "candidate_regression", "candidate_commit": "a" * 40, "image_id": digest,
                **{key: "a" * 64 for key in ("verify_artifact_sha256", "verify_review_sha256",
                                             "snapshot_digest", "recipe_digest")}})

        # The source run of the first case never reached its implementation; the last one cannot be read.
        for source, reason in ((self.source["run_id"], "change_is_not_in_head"),
                               (early, "change_began_before_adoption"),
                               (recovered_from(early), "change_began_before_adoption"),
                               ("f" * 32, "implementation_start_unknown")):
            with self.subTest(source), patch.object(test_workflow.Factory, "new_run",
                                                    lambda _factory, source=source: recovered_from(source)):
                _factory, run_id = self.run_until("report")
                self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), reason)

    def test_implementation_attempt_without_a_time_leaves_the_start_unknown(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "adopt")
        factory, run_id = self.run_until("spec")
        factory.require_operator_approval(run_id, "spec")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        self.store.approve_stage(run_id, "spec")
        for stage in ("implement", "preview", "verify", "report"):
            factory.run_stage(run_id, stage)
        # Factory 0.11.0 saved the same fields for a worker that failed midway.
        refused = self.store.load(run_id)["stages"]["implement"]["history"][0]
        self.assertFalse({"started_at_ms", "prerequisites"} & set(refused))
        self.assertEqual(self.refused(self.apply, identifier, run_id=run_id), "implementation_start_unknown")
        # A new run after the adoption, without such an attempt, can be linked.
        _factory, second = self.run_until("report")
        self.git("merge", "--no-edit", f"factory/{second}")
        self.assertEqual(self.apply(identifier, run_id=second)["state"], "applied")

    def test_start_is_unknown_for_a_missing_time_and_a_recovery_cycle(self):
        def run(name, *history, source=None):
            return {"run_id": name, "stages": {"implement": {"history": list(history)}},
                    **({"recovery": {"from_run": source}} if source else {})}

        timed = {"started_at_ms": 5, "prerequisites": {}}
        for name, runs in (
            ("no time", [run("a", {"prerequisites": {}}, timed)]),
            ("neither", [run("a", {}, timed)]),
            ("neither in the source", [run("a", timed, source="b"), run("b", {})]),
            ("own source", [run("a", timed, source="a")]),
            ("cycle", [run("a", timed, source="b"), run("b", timed, source="a")]),
        ):
            loads = iter(["loaded"] * 5)  # An endless walk fails here instead of hanging.

            def load(run_id, runs=runs, loads=loads):
                next(loads)
                return next(item for item in runs if item["run_id"] == run_id)

            with self.subTest(name):
                self.assertEqual(self.refused(improvements._implementation_started_at, SimpleNamespace(load=load), runs[0]),
                                 "implementation_start_unknown")
        self.assertEqual(improvements._implementation_started_at(
            SimpleNamespace(load=lambda _run_id: run("b", {**timed, "started_at_ms": 3})), run("a", timed, source="b")), 3)

    def test_applied_run_must_change_the_proposed_file_and_leave_the_rest(self):
        self.source = self.blocked_run()
        other = self.propose(self.addition_payload(target={"paths": ["index.html"], "change_paths": ["README.md"]}))
        wanted = self.propose(self.addition_payload())
        for identifier in (other, wanted):
            self.decide(identifier, "adopt")
        _factory, run_id = self.run_until("report")
        self.git("merge", "--no-edit", f"factory/{run_id}")
        self.assertEqual(self.refused(self.apply, other, run_id=run_id), "run_did_not_change_the_target")
        self.commit("README.md", "The covered behavior changed after the run.\n")
        self.assertEqual(self.refused(self.apply, wanted, run_id=run_id), "target_version_changed")

    def test_knowledge_correction_is_applied_only_with_the_next_approved_version(self):
        payload = self.knowledge_candidate()
        identifier = self.propose(payload)
        self.decide(identifier, "adopt")
        old = domain_knowledge.current(self.repo)["history"][-1]["approval_digest"]
        reason = "approval_is_not_the_current_knowledge_version"
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval=old), reason)
        node = domain_knowledge.current(self.repo)["nodes"][0]
        self.commit("rules.md", "Open on weekdays.\nThe shop is open on weekdays.\n")
        # The proposed material changed, so the correction has to be proposed on this version.
        self.assertEqual(self.view(identifier)["problems"], ["target_version_changed"])
        current = self.propose(payload)
        self.assertNotEqual(current, identifier)
        self.decide(current, "adopt")
        digest = self.knowledge("The shop is open on weekdays.", 2, withdraw=node["sources"])
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval=digest),
                         "change_does_not_use_the_proposed_source")
        self.assertEqual(self.refused(self.apply, current, knowledge_approval="f" * 64), reason)
        value = self.apply(current, knowledge_approval=digest)
        self.assertEqual(value["state"], "applied")
        result = value["history"][-1]["result"]
        self.assertEqual((result["approval_digest"], result["head_revision"]), (digest, self.repo.revision))
        self.assertEqual(result["approval_order"], "not_in_this_repository_at_adoption")
        self.assertEqual(result["source"]["blob"], self.git("rev-parse", "HEAD:rules.md"))

    def test_a_later_knowledge_version_is_not_the_adopted_correction(self):
        self.commit("rules.md", "Open on weekdays.\nThe shop is open.\nThe shop is open on weekdays.\n")
        self.knowledge("Open on weekdays.", 1)
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload(
            kind="knowledge_correction", target={"knowledge_id": "hours", "source_paths": ["rules.md"]}))
        self.decide(identifier, "adopt")
        for line, text in ((2, "The shop is open."), (3, "The shop is open on weekdays.")):
            node = domain_knowledge.current(self.repo)["nodes"][0]
            digest = self.knowledge(text, line, withdraw=node["sources"])
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval=digest), "target_version_changed")

    def test_staged_knowledge_is_not_an_applied_version(self):
        identifier = self.propose(self.knowledge_candidate())
        self.decide(identifier, "adopt")
        with patch.object(self, "git", side_effect=lambda *args: None if args[0] == "commit"
                          else self.base.git_text(*args)):
            node = domain_knowledge.current(self.repo)["nodes"][0]
            digest = self.knowledge("Open", 1, withdraw=node["sources"], quote="Open on weekdays.")
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval=digest), "knowledge_is_not_committed")

    def test_a_person_decides_and_a_refusal_saves_nothing(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        args = ("--candidate", identifier, "--decision", "adopt", "--reason", "Reviewed.")
        code, _value, stderr = self.cli("decide", *args, confirm=refuse)
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "human_confirmation_required"))
        self.assertEqual(self.view(identifier)["state"], "proposed")
        self.assertEqual(self.refused(self.decide, identifier, "adopt",
                                      confirm=lambda *_: self.decide(identifier, "reject")),
                         "candidate_changed_during_confirmation")
        self.assertEqual(self.view(identifier)["state"], "rejected")
        self.assertEqual(self.refused(self.decide, identifier, "adopt",
                                      confirm=lambda *_: self.commit("README.md", "Moved on.\n")),
                         "target_version_changed")

    def test_secrets_and_private_run_text_are_refused_and_not_echoed(self):
        self.source = self.blocked_run()
        secret = "ghp_" + "a1B2" * 9
        code, _value, stderr = self.cli("propose", payload=self.addition_payload(reproduction=f"Use {secret} here."))
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "text_invalid_or_sensitive"))
        self.assertNotIn(secret, stderr)
        body = self.store.load(self.source["run_id"])["issue"]["body"]
        self.assertEqual(self.refused(self.propose, self.addition_payload(change="Note: " + body)),
                         "text_copies_private_evidence")
        self.assertFalse((self.store.state_dir / "improvements.sqlite3").exists())
        identifier = self.propose(self.addition_payload())
        self.assertEqual(self.refused(self.decide, identifier, "hold", "Because: " + body),
                         "text_copies_private_evidence")
        self.assertEqual(self.refused(self.propose, self.addition_payload(
            target={"paths": ["../outside"], "change_paths": ["index.html"]})), "target_paths_invalid")

    @stops_at_a_block
    def test_copies_of_every_private_text_that_the_run_stores_are_refused(self):
        agents = CorrectedRequirementAgents()
        factory = self.base.factory = test_workflow.Factory(self.repo, agents, test_workflow.recipe())
        run_id = factory.new_run()
        self.base.run_before_issue(run_id)
        factory.bind_issue(run_id, "example/project#7", self.base.fixture)
        self.base.triage_bound_issue(factory, run_id)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")
        self.source = {"run_id": run_id, "stage": "requirements", "attempt": 1}
        state = self.store.load(run_id)
        blocked, passed = agents.candidate_texts
        identifier = self.propose(self.addition_payload())
        self.assertEqual(self.refused(self.propose, self.addition_payload(change=blocked)), "text_copies_private_evidence")
        factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        for text in (blocked, passed):
            self.assertEqual(self.refused(self.propose, self.addition_payload(change=text)), "text_copies_private_evidence")

        text = "Synthetic Person confirmed this limit by phone on Monday."
        empty = {name: {"history": []} for name in state["stages"]}
        for name, change in (
            ("title", {"issue": {"title": text}}), ("body", {"issue": {"body": text}}),
            ("answer", {"clarification": {"answers": [{"answer": text}]}}),
            ("question", {"clarification": {"question": {"why": text}}}),
            ("requirements", {"stages": {**empty, "requirements": {"history": [], "artifact": {"summary": text}}}}),
            ("spec", {"stages": {**empty, "spec": {"history": [], "artifact": {"summary": text}}}}),
        ):
            with self.subTest(name):
                saved = {"run_id": run_id, "stages": empty, **change}
                self.assertTrue(improvements._copies_private_text(self.store, saved, ["Note: " + text]))
                self.assertFalse(improvements._copies_private_text(self.store, saved, ["Unrelated words " * 5]))
        # An ID or a path is not prose, and a proposal may have to name it.
        path = "tests/" + "a" * 60 + ".py"
        named = {"run_id": run_id, "stages": {**empty, "spec": {"history": [], "artifact": {"path": path}}}}
        self.assertFalse(improvements._copies_private_text(self.store, named, ["Change " + path]))
        with closing(self.store._connect(run_id)) as db, db:
            db.execute("DELETE FROM requirement_candidate_evidence")
        self.assertEqual(self.refused(self.propose, self.addition_payload(change="New words.")),
                         "private_text_cannot_be_checked")
        self.assertEqual(self.refused(self.decide, identifier, "adopt"), "private_text_cannot_be_checked")
        for decision, result in (("hold", "held"), ("reject", "rejected")):
            self.assertEqual(self.decide(identifier, decision)["state"], result)
        # What is still stored is still compared.
        self.assertEqual(self.refused(self.decide, identifier, "hold", passed), "text_copies_private_evidence")

    def test_one_unreadable_candidate_text_does_not_hide_the_others(self):
        agents = test_workflow.RequirementRepairAgents()
        factory = self.base.factory = test_workflow.Factory(self.repo, agents, test_workflow.recipe())
        run_id = factory.new_run()
        self.base.run_before_issue(run_id)
        factory.bind_issue(run_id, "example/project#7", self.base.fixture)
        self.base.triage_bound_issue(factory, run_id)
        for retry_reason in (None, "review_feedback_applied"):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "requirements", retry_reason=retry_reason)
        self.source = {"run_id": run_id, "stage": "requirements", "attempt": 1}
        identifier = self.propose(self.addition_payload())
        damaged = {"text": "damaged", "blob": b'{"requirements": "\xff"}', "too deep to parse": "[" * 200_000,
                   "too deep to walk": '{"requirements": ' + "[" * 3_000 + "]" * 3_000 + "}",
                   "long number": '{"requirements": ' + "1" * 5_000 + "}"}
        for name, payload in damaged.items():
            with closing(self.store._connect(run_id)) as db, db:
                db.execute("UPDATE requirement_candidate_evidence SET payload=? WHERE attempt=1", (payload,))
            for decision, result in (("hold", "held"), ("reject", "rejected")):
                with self.subTest(name, decision=decision):
                    self.assertEqual(self.refused(self.decide, identifier, decision,
                                                  "Because: " + agents.candidate_texts[1]),
                                     "text_copies_private_evidence")
                    self.assertEqual(self.decide(identifier, decision)["state"], result)
            with self.subTest(name, decision="adopt"):
                self.assertEqual(self.refused(self.decide, identifier, "adopt"), "private_text_cannot_be_checked")

    def test_reason_is_compared_with_the_run_when_its_retrospective_is_gone(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        body = self.store.load(self.source["run_id"])["issue"]["body"]
        with patch("factory.retrospective.load", return_value={}):
            for decision, result in (("hold", "held"), ("reject", "rejected")):
                with self.subTest(decision):
                    self.assertEqual(self.refused(self.decide, identifier, decision, "Because: " + body),
                                     "text_copies_private_evidence")
                    self.assertEqual(self.decide(identifier, decision)["state"], result)
            self.assertEqual(self.refused(self.decide, identifier, "adopt"), "evidence_not_found")
        # Without the run itself nothing is left to compare, and the candidate can still be closed.
        with patch.object(self.store, "load", side_effect=StateError("gone")):
            self.assertEqual(self.decide(identifier, "reject")["state"], "rejected")

    def test_knowledge_approved_before_adoption_is_not_its_result(self):
        self.commit("rules.md", "Open on weekdays.\nThe shop is open on weekdays.\n")
        self.knowledge("Open on weekdays.", 1)
        self.source = self.blocked_run()
        node, main = domain_knowledge.current(self.repo)["nodes"][0], self.git("rev-parse", "--abbrev-ref", "HEAD")
        self.git("checkout", "-b", "side")
        early = self.knowledge("The shop is open on weekdays.", 2, withdraw=node["sources"])
        self.git("checkout", main)
        identifier = self.propose(self.addition_payload(
            kind="knowledge_correction", target={"knowledge_id": "hours", "source_paths": ["rules.md"]}))
        event = self.decide(identifier, "adopt")["history"][-1]
        self.assertEqual(event["other_known_approvals"], [early])
        self.git("merge", "--ff-only", "side")
        self.assertEqual(self.refused(self.apply, identifier, knowledge_approval=early), "change_began_before_adoption")
        # The branch is gone, but the reflog still holds it.
        self.git("reset", "--hard", "HEAD~1")
        self.git("branch", "-D", "side")
        self.assertEqual(improvements._other_approvals(self.repo, "hours"), [early])

    def test_knowledge_staged_in_another_worktree_is_known_at_adoption(self):
        self.commit("rules.md", "Open on weekdays.\nThe shop is open on weekdays.\n")
        self.knowledge("Open on weekdays.", 1)
        node = domain_knowledge.current(self.repo)["nodes"][0]
        self.git("worktree", "add", "--detach", str(self.base.root / "other"))
        root, self.base.repo_root = self.base.repo_root, self.base.root / "other"
        with patch.object(self, "git", lambda *_: None):
            staged = self.knowledge("The shop is open on weekdays.", 2, withdraw=node["sources"])
        self.base.repo_root = root
        self.assertEqual(improvements._other_approvals(self.repo, "hours"), [staged])

    def test_changed_records_are_refused(self):
        self.source = self.blocked_run()
        identifier = self.propose(self.addition_payload())
        self.decide(identifier, "reject")
        with closing(sqlite3.connect(self.store.state_dir / "improvements.sqlite3")) as db, db:
            db.execute("UPDATE events SET payload=replace(payload, 'reject', 'adopt')")
        self.assertEqual(self.refused(self.view, identifier), "candidate_record_changed")
        self.assertEqual(self.cli("list")[0], 1)

    def test_list_without_candidates_creates_nothing(self):
        self.assertEqual(self.cli("list")[1], {"candidates": []})
        self.assertFalse((self.store.state_dir / "improvements.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
