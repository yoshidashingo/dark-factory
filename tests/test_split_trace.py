"""Following a split issue to one integrated commit, with real local runs and fake agents."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory import delivery, domain_knowledge, issue_refine, knowledge, split_trace
from factory.sources import Repository
from factory.state import StateError, Store
from factory.workflow import Factory
from test_workflow import FakeDeployment, FixtureAgents, recipe

FACTORY = Path(__file__).resolve().parents[1] / "plugins/factory/bin/factory"
REQUEST = "- 注文を取り消せるようにする\n- 取り消し後は発送を停止する\n- 取り消しを通知する\n- 帳票に反映する"


class ChildAgents(FixtureAgents):
    """Answer for one child: ``needs`` maps its requirement IDs to check IDs."""

    def __init__(self, path, content, needs):
        super().__init__()
        self.scoped_source_path, self.content, self.needs = path, content, needs

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if role == "worker" and stage == "requirements":
            first = response["requirements"][0]
            response["requirements"] = [dict(first, id=ident, text="Private wording " + ident)
                                        for ident in self.needs]
        elif role == "worker" and stage == "spec":
            first = response["criteria"][0]
            response["criteria"] = [
                dict(first, id=f"AC-{n:03d}", requirement_id=ident, check_ids=list(checks))
                for n, (ident, checks) in enumerate(self.needs.items(), 1)]
        elif role == "worker" and stage == "implement":
            response["edits"] = [{"path": self.scoped_source_path, "content": self.content}]
        return response, metadata


class SnapshotDeployment(FakeDeployment):
    """A check passes when its file holds every word of its command."""

    image = "sha256:" + "a" * 64  # what the image tag of the recipe resolves to now

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.health["image_id"] = self.image

    def _run_checks(self, checks):
        rows = super()._run_checks(checks)
        for row in rows:
            _marker, page, *words = row["argv"]
            file = self.snapshot / (page + ".html")
            text = file.read_text(encoding="utf-8") if file.is_file() else ""
            row["passed"] = all(word in text for word in words)
            row["exit_code"] = 0 if row["passed"] else 1
        return rows


PAGES = ["notice.html", "orders.html", "report.html", "screen.html", "ship.html"]


def check(ident, path, *words, category="acceptance", compare=False):
    value = {"id": ident, "category": category, "description": "Private description of " + ident,
             # A recipe that names a changed file would raise its risk band.
             "argv": ["has", path.removesuffix(".html"), *words]}
    if category == "acceptance":
        value["regression_paths"] = PAGES
    if compare:
        value["baseline_mode"] = "compare"
    return value


class SplitTraceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        for target, options in (
            ("factory.workflow.preview.deployment", {"new": SnapshotDeployment}),
            ("factory.workflow._default_snapshot_root", {"return_value": base / "snapshots"}),
            ("factory.runtime_auth.default_key_path", {"return_value": base / "config" / "runtime-auth.key"}),
            ("factory.workflow.preview.run_residue",
             {"return_value": {"status": "absent", "active": 0, "expired": 0}}),
        ):
            patcher = patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.base, self.root = base, base / "repo"
        self.root.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Factory Tests")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("remote", "add", "origin", "https://github.com/example/shop.git")
        for name in PAGES:
            (self.root / name).write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.start = self.git("rev-parse", "HEAD")
        self.request = {"title": "", "body": REQUEST, "url": ""}
        self.reqs = [r["id"] for r in issue_refine._requirements(issue_refine._request(REQUEST))]
        self.a, self.b, self.c, self.d = self.reqs
        self.split = {"request": REQUEST, "issues": [
            {"id": "api", "title": "API", "covers": [self.a, self.b], "depends_on": []},
            {"id": "screen", "title": "画面", "covers": [self.a], "depends_on": ["api"]},
            {"id": "ship", "title": "配送", "covers": [self.b], "depends_on": ["api"]},
            {"id": "notice", "title": "通知", "covers": [self.c], "depends_on": []},
        ], "exclusions": [{"requirement": self.d, "reason": "次の版で扱う", "confirmation": "skip-report"}]}
        # Requirement A has two children. A person decided that it needs no joint check.
        self.extra = {"joint_checks_not_needed": [
            {"requirement": self.a, "reason": "画面は操作を一つだけ呼ぶ", "confirmation": "no-joint"}]}
        self.numbers = {"api": 11, "screen": 12, "ship": 13, "notice": 14}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    @staticmethod
    def recipe(*checks):
        value = recipe()
        value["checks"] = [check("page", "orders.html", category="static"), *checks,
                           check("no-secret", "orders.html", category="red_team")]
        return value

    def execute(self, number, path, content, needs, *checks, revision=None, through="verify"):
        """Run one issue through the real stages and return (run ID, candidate commit)."""
        self.git("checkout", "-q", "--detach", revision or self.start)
        try:
            factory = Factory(Repository(self.root), ChildAgents(path, content, needs), self.recipe(*checks))
            run_id = factory.new_run()
            fixture = self.base / "issue.json"
            fixture.write_text(json.dumps({
                "number": number, "title": "Private title", "body": "Private body of the child issue.",
                "state": "OPEN", "url": f"https://github.com/example/shop/issues/{number}",
                "repository": "example/shop"}), encoding="utf-8")
            for stage in ("analyze", "graph", "issue", "requirements", "spec", "implement", "preview", "verify"):
                if stage == "issue":
                    factory.bind_issue(run_id, f"example/shop#{number}", fixture)
                    factory.triage_issue_intake(run_id)
                    continue
                try:
                    factory.run_stage(run_id, stage)
                except StateError:
                    # A failed check blocks the verification, which stays on record.
                    if factory.store.load(run_id)["stages"]["verify"]["status"] != "blocked":
                        raise
                if stage == through:
                    break
            self.factory = factory
            state = factory.store.load(run_id)
            preview = state["stages"]["preview"].get("artifact") or {}
            return run_id, preview.get("commit")
        finally:
            self.git("reset", "-q", "--hard")  # drops the issue asset that the stages staged
            self.git("checkout", "-q", "main")

    def merge(self, *commits):
        for commit in commits:
            self.git("merge", "-q", "--no-ff", "-m", "integrate", commit)
        return self.git("rev-parse", "HEAD")

    def checks(self, compare=False):
        words = {"api-cancel": ("orders.html", "cancel"), "api-stop": ("orders.html", "stop"),
                 "screen-cancel": ("screen.html", "cancel"), "ship-stop": ("ship.html", "stop"),
                 "notice-sent": ("notice.html", "sent")}
        return {ident: check(ident, path, word, compare=compare)
                for ident, (path, word) in words.items()}

    def children(self, *names):
        """Verify the named children, or all four, on the same base commit."""
        known = {"api": ("orders.html", "cancel stop\n", {"REQ-001": ["api-cancel"], "REQ-002": ["api-stop"]}),
                 "screen": ("screen.html", "cancel\n", {"REQ-001": ["screen-cancel"]}),
                 "ship": ("ship.html", "stop\n", {"REQ-001": ["ship-stop"]}),
                 "notice": ("notice.html", "sent\n", {"REQ-001": ["notice-sent"]})}
        self.runs = {}
        for name in names or known:
            path, content, needs = known[name]
            used = [self.checks()[ident] for idents in needs.values() for ident in idents]
            self.runs[name] = self.execute(self.numbers[name], path, content, needs, *used)
        return {name: commit for name, (_run, commit) in self.runs.items()}

    def decide(self, ident, text, **fields):
        """A person approves a decision, and it is committed."""
        repo = Repository(self.root)
        proposal = {"entries": [{"id": ident, "label": ident, "context": "分割", "kind": "decision",
                                 "text": text, "evidence": {"user_quote": text}, **fields}], "edges": []}
        digest = domain_knowledge.run(repo, "propose", proposal)["approval_digest"]
        domain_knowledge.run(repo, "apply", proposal, digest, confirm=lambda *_args: None)
        self.git("commit", "-qm", "knowledge")

    def verify_at(self, commit, *extra, number=90, only=None):
        """Run every child's checks, or only the named ones, against ``commit`` as the base of another run."""
        accepted = check("report-page", "report.html")
        checks = [c for ident, c in self.checks(compare=True).items() if only is None or ident in only]
        run_id, _commit = self.execute(number, "report.html", f"checked {number}\n", {"REQ-001": ["report-page"]},
                                       accepted, *checks, *extra, revision=commit)
        return run_id

    def query(self, commit, verifications=(), **extra):
        repo = Repository(self.root)
        drafts = {d["id"]: issue_refine._digest(d) for d in self.split["issues"]}
        children = [{"id": name, "repository": "example/shop", "issue_number": self.numbers[name],
                     "draft_sha256": drafts[name], "run_id": self.runs[name][0]}
                    for name in self.runs]
        for child in children:
            if child["id"] == "api" and self.split["issues"][0]["covers"] == [self.a, self.b]:
                child["links"] = {self.a: ["REQ-001"], self.b: ["REQ-002"]}
        payload = {"split": self.split, "integration_commit": commit, "children": children,
                   "verifications": [v if isinstance(v, dict) else {"children": [c["id"] for c in children],
                                                                     "run_id": v} for v in verifications]}
        payload.update(self.extra)
        payload.update(extra)
        self.payload = payload
        return split_trace.run(repo, payload)

    @staticmethod
    def states(result):
        return [r["status"] for r in result["requirements"]]

    @staticmethod
    def of(result, name):
        return next(c for c in result["children"] if c["id"] == name)

    def test_only_the_repaired_row_changes_until_everything_is_met(self):
        self.decide("skip-report", f"対象外: {self.d}")
        self.decide("no-joint", f"結合検査不要: {self.a} (example/shop#11, example/shop#12)")
        commits = self.children()
        flow = check("flow", "ship.html", "stop", "joined", compare=True)
        api_only = self.merge(commits["api"])
        notice_run = self.runs["notice"]
        c = self.checks()
        self.runs["notice"] = self.execute(14, "notice.html", "sent\n", {"REQ-001": ["notice-sent"]},
                                           c["notice-sent"], through="spec")
        first = self.query(api_only, [self.verify_at(api_only)])
        # A lacks the screen, C is approved only up to its specification, D is not counted as met.
        self.assertEqual(self.states(first), ["not_integrated", "not_integrated", "partially_approved", "excluded"])
        self.assertEqual(first["requirements"][0]["children"], {"api": "met", "screen": "not_integrated"})
        self.assertEqual((self.of(first, "notice")["through"], first["counts"]),
                         ("spec", {"met": 0, "excluded": 1, "open": 3}))

        self.runs["notice"] = notice_run
        broken = self.merge(commits["screen"], commits["ship"], commits["notice"])
        waiting = self.query(broken)
        self.assertEqual(self.states(waiting), ["reverification_pending"] * 3 + ["excluded"])
        self.assertEqual(waiting["requirements"][0]["not_covered_by_checks"]["reason"], "joint_check_not_needed")
        self.assertEqual(waiting["requirements"][1]["not_covered_by_checks"]["reason"], "no_joint_check_declared")
        joint = self.verify_at(broken, flow)
        digest = self.factory.store.get_artifact(joint, "preview")["recipe_digest"]
        declared = [{"id": "flow", "recipe_sha256": digest, "requirements": [self.b]}]
        # Each child passes alone, while the joint check fails: a regression of B only.
        second = self.query(broken, [joint], joint_checks=declared)
        self.assertEqual(self.states(second), ["met", "integration_check_failed", "met", "excluded"])
        self.assertEqual(second["requirements"][1]["joint_checks"],
                         [{"id": "flow", "integration": "failed", "reason": "baseline",
                           "belongs_to": [], "refused": None}])
        self.assertEqual(second["status"], "incomplete")
        renamed = self.query(broken, [joint], joint_checks=[dict(declared[0], recipe_sha256="0" * 64)])
        self.assertEqual(renamed["joint_checks"][0]["integration"], "pending")
        self.assertIn("joint check flow is declared (pending)", " ".join(renamed["summary"]))
        # The query may leave out the run that failed. The local store still knows it.
        passing = self.verify_at(broken, number=91)
        hidden = self.query(broken, [passing], joint_checks=declared)
        self.assertEqual((hidden["status"], hidden["requirements"][1]["joint_checks"][0]["reason"]),
                         ("incomplete", "local_run_not_named_in_query"))
        undeclared = self.query(broken, [joint])
        self.assertEqual(undeclared["unexplained_failures"], [{"run_id": joint, "check_id": "flow"}])
        self.assertEqual(undeclared["local_failures"], [])
        self.assertEqual((undeclared["status"], self.states(undeclared)[1]), ("incomplete", "joint_check_missing"))

        (self.root / "ship.html").write_text("stop joined\n", encoding="utf-8")
        self.git("commit", "-qam", "repair")
        fixed = self.git("rev-parse", "HEAD")
        # The old success belongs to another commit and is not used again.
        old = self.query(fixed, [joint], joint_checks=declared)
        self.assertEqual((old["verifications"][0]["status"], self.states(old)[0]),
                         ("other_commit", "reverification_pending"))
        again = self.verify_at(fixed, flow)
        third = self.query(fixed, [again], joint_checks=declared)
        self.assertEqual(self.states(third), ["met", "met", "met", "excluded"])
        self.assertEqual((third["status"], third["counts"]), ("complete", {"met": 3, "excluded": 1, "open": 0}))
        self.assertTrue(third["summary"][0].endswith("3 met, 1 excluded, 0 open"))
        self.assertIn(f"{self.b}: joint check flow is accepted (passed). This tool cannot judge what it covers.",
                      third["summary"])
        self.assertIn("cannot judge what a check covers", third["limits"][0])
        # Each commit keeps its own result, whatever is asked in between.
        self.assertEqual(self.states(self.query(broken, [joint], joint_checks=declared)), self.states(second))
        self.assertNotIn("Private", json.dumps(third))

    def test_integration_failure_names_the_child_criterion(self):
        commits = self.children("api", "ship", "notice")
        self.merge(*commits.values())
        (self.root / "orders.html").write_text("cancel\n", encoding="utf-8")
        self.git("commit", "-qam", "lose the stop")
        target = self.git("rev-parse", "HEAD")
        result = self.query(target, [self.verify_at(target)])
        self.assertEqual(self.states(result)[:3], ["unassigned", "integration_check_failed", "met"])
        api = self.of(result, "api")["requirements"]
        self.assertEqual([r["status"] for r in api], ["met", "integration_check_failed"])
        self.assertEqual(api[1]["criteria"][0]["checks"][0],
                         {"id": "api-stop", "child": "passed", "integration": "failed", "reason": "baseline"})

    def test_same_ids_in_two_children_never_stand_in_for_each_other(self):
        self.split = {"request": "- 注文を取り消せるようにする", "issues": [
            {"id": "api", "covers": self.reqs[:1]}, {"id": "screen", "covers": self.reqs[:1]}]}
        self.b = self.a
        one = check("accept", "orders.html", "cancel", compare=True)
        two = check("accept", "screen.html", "cancel", compare=True)
        self.runs = {
            "api": self.execute(11, "orders.html", "cancel\n", {"REQ-001": ["accept"]}, one),
            "screen": self.execute(12, "screen.html", "cancel\n", {"REQ-001": ["accept"]}, two)}
        target = self.merge(self.runs["api"][1], self.runs["screen"][1])

        def ask(verifications, *more):
            repo = Repository(self.root)
            return split_trace.run(repo, {"split": self.split, "integration_commit": target, "children": [
                {"id": n, "repository": "example/shop", "issue_number": self.numbers[n], "run_id": self.runs[n][0],
                 "draft_sha256": issue_refine._digest(d)} for n, d in zip(self.runs, self.split["issues"])] + list(more),
                "verifications": verifications, **self.extra})

        self.decide("no-joint", f"結合検査不要: {self.a} example/shop#11 example/shop#12")
        page = check("report-page", "report.html")
        run_one, _ = self.execute(90, "report.html", "one\n", {"REQ-001": ["report-page"]}, page, one, revision=target)
        run_two, _ = self.execute(91, "report.html", "two\n", {"REQ-001": ["report-page"]}, page, two, revision=target)
        both = ["api", "screen"]
        result = ask([{"children": both, "run_id": run_one}])
        self.assertEqual(result["requirements"][0]["children"], {"api": "met", "screen": "reverification_pending"})
        self.assertEqual(self.of(result, "screen")["requirements"][0]["criteria"][0]["checks"][0]["reason"],
                         "check_definition_differs")
        # The result must also be attributed to the child.
        self.assertEqual(ask([{"children": ["screen"], "run_id": run_one}])["requirements"][0]["children"]["api"],
                         "reverification_pending")
        done = ask([{"children": both, "run_id": run_one}, {"children": both, "run_id": run_two}])
        self.assertEqual((done["status"], self.states(done)), ("complete", ["met"]))
        # A mapping that no draft of this split explains keeps the whole incomplete.
        left = ask([{"children": both, "run_id": run_one}, {"children": both, "run_id": run_two}],
                   {"id": "old", "repository": "example/shop", "issue_number": 99})
        self.assertEqual((left["status"], self.states(left), left["unknown_children"]), ("incomplete", ["met"], ["old"]))

    def test_evidence_of_another_issue_repository_or_draft_is_not_used(self):
        commits = self.children("ship", "notice")
        target = self.merge(*commits.values())
        verified = self.verify_at(target)
        self.assertEqual(self.states(self.query(target, [verified]))[2], "met")
        base = copy.deepcopy(self.payload)
        repo = Repository(self.root)

        def ask(change):
            payload = copy.deepcopy(base)
            change({c["id"]: c for c in payload["children"]}, payload)
            return split_trace.run(repo, payload)

        def other_run(children, _payload):
            children["notice"]["run_id"] = self.runs["ship"][0]
        result = ask(other_run)
        self.assertEqual((self.states(result)[2], self.of(result, "notice")["evidence"]["run"]),
                         ("evidence_missing", "other_issue"))

        def other_repository(children, _payload):
            children["notice"]["repository"] = "example/other"
        self.assertEqual(self.states(ask(other_repository))[2], "evidence_missing")

        def unassigned(_children, payload):
            payload["children"] = [c for c in payload["children"] if c["id"] != "notice"]
        self.assertEqual(self.states(ask(unassigned))[2], "unassigned")

        def unknown_run(children, _payload):
            children["notice"]["run_id"] = "0" * 32
        result = ask(unknown_run)
        self.assertEqual((self.states(result)[2], self.of(result, "notice")["evidence"]["run"]),
                         ("evidence_missing", "unavailable"))

        # A new version of one draft makes only its own mapping old.
        def new_version(_children, payload):
            payload["split"]["issues"][3]["title"] = "通知と記録"
        result = ask(new_version)
        self.assertEqual((self.states(result)[2], self.of(result, "ship")["status"]), ("mapping_outdated", "met"))
        self.assertNotEqual(result["split_sha256"], split_trace.run(repo, base)["split_sha256"])

        def removed(_children, payload):
            del payload["split"]["issues"][3]
        result = ask(removed)
        self.assertEqual((result["unknown_children"], self.states(result)[2]), (["notice"], "unassigned"))

        def twice(children, _payload):
            children["notice"]["issue_number"] = self.numbers["ship"]
        with self.assertRaises(ValueError):
            ask(twice)

        path = self.factory.store.run_dir(self.runs["notice"][0]) / "state.sqlite3"
        path.write_bytes(b"damaged")
        result = split_trace.run(repo, base)
        self.assertEqual((self.states(result)[2], self.of(result, "notice")["evidence"]["run"]),
                         ("evidence_missing", "damaged"))

    def test_failed_child_verification_and_missing_approval(self):
        c = self.checks()
        self.runs = {"notice": self.execute(14, "notice.html", "nothing\n", {"REQ-001": ["notice-sent"]},
                                            c["notice-sent"])}
        result = self.query(self.start)
        self.assertEqual(self.states(result)[2], "check_failed")
        self.assertEqual(self.of(result, "notice")["failed_checks"], ["notice-sent"])
        target = self.merge(*self.children("notice").values())
        self.factory.store.require_operator_approval(self.runs["notice"][0], "verify")
        self.assertEqual(self.states(self.query(target))[2], "partially_approved")
        self.factory.store.approve_stage(self.runs["notice"][0], "verify")
        self.assertEqual(self.states(self.query(target))[2], "reverification_pending")
        waiting = self.verify_at(target)
        self.factory.store.require_operator_approval(waiting, "verify")
        result = self.query(target, [waiting])
        self.assertEqual((self.states(result)[2], result["verifications"][0]["status"]),
                         ("reverification_pending", "not_approved"))

    def test_other_lineage_needs_an_approved_decision(self):
        commits = self.children("ship", "notice")
        self.git("merge", "-q", "--squash", commits["notice"])
        self.git("commit", "-qm", "squash")
        squashed = self.git("rev-parse", "HEAD")
        result = self.query(squashed, [self.verify_at(squashed)])
        self.assertEqual(self.states(result)[2], "integration_unconfirmed")
        self.assertEqual(self.of(result, "ship")["status"], "not_integrated")
        notice = self.payload["children"][1]
        for decision, text in (("rejected", f"example/shop#14 {commits['notice']} {squashed}"),
                               ("other", f"統合済み: example/shop#1 {commits['notice']} {squashed}"),
                               ("squash", f"統合済み: example/shop#14 の {commits['notice']} を {squashed} に適用")):
            notice.update(applied_as=squashed, decision=decision)
            before = split_trace.run(Repository(self.root), self.payload)
            self.assertEqual(self.states(before)[2], "integration_unconfirmed")
            self.decide(decision, text)
            after = split_trace.run(Repository(self.root), self.payload)
            self.assertEqual(self.states(after)[2], "met" if decision == "squash" else "integration_unconfirmed")
        # The decision does not reach a commit that lacks the applied change.
        self.payload["integration_commit"] = self.start
        self.assertEqual(self.states(split_trace.run(Repository(self.root), self.payload))[2],
                         "integration_unconfirmed")

    def test_exclusion_needs_a_reason_and_an_approved_decision(self):
        self.runs = {}
        self.assertEqual(self.states(self.query(self.start))[3], "exclusion_unconfirmed")
        self.decide("skip-report", f"{self.d} は必ず実装する")
        self.assertEqual(self.states(self.query(self.start))[3], "exclusion_unconfirmed")
        self.decide("skip", f"対象外: {self.d}")
        self.split["exclusions"][0]["confirmation"] = "skip"
        self.assertEqual(self.states(self.query(self.start))[3], "excluded")
        for reason in ("", None):
            self.split["exclusions"][0]["reason"] = reason
            if reason is None:
                del self.split["exclusions"][0]["reason"]
            result = self.query(self.start)
            self.assertEqual((self.states(result)[3], result["counts"]["excluded"]), ("exclusion_unconfirmed", 0))
        self.split["exclusions"] = []
        self.assertEqual(self.states(self.query(self.start))[3], "unassigned")

    def test_new_clone_shows_what_it_can_and_a_receipt_must_match_the_commit(self):
        self.children("notice")
        run_id, commit = self.runs["notice"]
        self.git("merge", "-q", "--ff-only", commit)
        self.factory.materialize_issue(run_id)
        self.git("commit", "-qm", "asset")
        head = self.git("rev-parse", "HEAD")
        receipt = delivery.create_receipt(self.factory.repo, self.factory.store, run_id)
        local = self.root
        self.root = self.base / "clone"
        subprocess.run(["git", "clone", "-q", str(local), str(self.root)], check=True)
        at_commit = self.query(commit)
        notice = self.of(at_commit, "notice")
        self.assertEqual(notice["evidence"]["used"], "committed_asset")
        self.assertEqual((notice["evidence"]["run"], notice["evidence"]["asset"], notice["status"]),
                         ("unavailable", "read", "result_unconfirmed"))
        # Anyone who can commit can write an asset, so its own claim completes nothing.
        self.assertEqual(at_commit["requirements"][2]["evidence_labels"], ["unsigned_asset"])
        self.assertIn("[unsigned_asset]", next(l for l in at_commit["summary"] if l.startswith(self.c)))
        self.assertTrue(at_commit["summary"][0].endswith("[unsigned_asset]"))
        later = self.query(head)
        self.assertEqual((self.states(later)[2], later["requirements"][2]["evidence_labels"]),
                         ("reverification_pending", ["unsigned_asset"]))

        def bound_to(target, repository="example/shop"):
            value = copy.deepcopy(receipt)
            value["identity"].update(candidate_sha=target, repository=repository)
            del value["receipt_sha256"]
            value["receipt_sha256"] = delivery.canonical_sha256(value)
            return value

        def ask(value):
            return self.query(head, [{"children": ["notice"], "receipt": value}])

        self.assertEqual(ask(receipt)["verifications"][0]["status"], "other_commit")
        # Nothing here tells what the check runs, so its ID is enough to refuse it.
        own = self.query(head, joint_checks=[{"id": "notice-sent", "recipe_sha256": "1" * 64, "requirements": [self.c]}])
        self.assertEqual((own["joint_checks"][0]["belongs_to"], own["requirements"][2]["joint_checks"][0]["refused"]),
                         (["notice"], "decision_missing"))
        accepted = ask(bound_to(head))
        self.assertEqual((self.states(accepted)[2], accepted["verifications"][0]["status"]),
                         ("result_unconfirmed", "integrity_only"))
        self.assertEqual(self.states(ask(bound_to(head, "example/other")))[2], "reverification_pending")
        damaged = dict(bound_to(head), receipt_sha256="0" * 64)
        self.assertEqual((self.states(ask(damaged))[2], ask(damaged)["verifications"][0]["status"]),
                         ("reverification_pending", "damaged"))
        other = bound_to(head)
        other["identity"]["recipe_sha256"] = "1" * 64
        del other["receipt_sha256"]
        other["receipt_sha256"] = delivery.canonical_sha256(other)
        self.assertEqual(self.states(ask(other))[2], "reverification_pending")
        # Where the run is present, the receipt must agree with it.
        self.root = local
        forged = ask(bound_to(head))
        self.assertEqual((self.states(forged)[2], forged["verifications"][0]["status"]),
                         ("reverification_pending", "differs_from_run"))
        genuine = self.query(commit, [{"children": ["notice"], "receipt": receipt}])
        self.assertEqual(genuine["verifications"][0]["status"], "read")

        asset = self.root / ".dark-factory/issues/issue-14.json"
        original = json.loads(asset.read_bytes())
        for change, state in (({"issue_number": 15}, "other_issue"), ({"repository": "example/other"}, "other_issue"),
                              ({"criteria": [{"id": "AC-001", "requirement_id": "REQ-009",
                                              "check_ids": ["notice-sent"]}]}, "damaged")):
            asset.write_bytes(knowledge._history_bytes(dict(original, **change)))
            self.git("commit", "-qam", "other asset")
            self.runs["notice"] = ("0" * 32, commit)
            result = self.of(self.query(commit), "notice")
            self.assertEqual((result["status"], result["evidence"]["asset"]), ("evidence_missing", state))
        # A criterion without a check proves nothing.
        orphan = dict(original, criteria=[dict(original["criteria"][0], check_ids=[])])
        asset.write_bytes(knowledge._history_bytes(orphan))
        self.git("commit", "-qam", "orphan")
        self.assertEqual(self.states(self.query(commit))[2], "evidence_missing")

    def only_notice(self):
        """Narrow the split to one requirement and its child, so nothing else can keep it open."""
        self.split = {"request": "- 取り消しを通知する", "issues": [{"id": "notice", "covers": [self.c]}]}
        self.extra, self.used = {}, {"notice-sent"}
        return self.merge(*self.children("notice").values())

    def forge(self, target, name, **identity):
        """Rewrite a genuine receipt for another commit and an unknown run, and renew its digest."""
        value = delivery.create_receipt(self.factory.repo, self.factory.store, self.runs[name][0])
        value["identity"].update(candidate_sha=target, run_id="0" * 32,
                                 candidate_ref="refs/heads/factory/" + "0" * 32, **identity)
        del value["receipt_sha256"]
        value["receipt_sha256"] = delivery.canonical_sha256(value)
        return value

    def test_a_receipt_without_its_run_never_completes_the_split(self):
        self.only_notice()
        (self.root / "notice.html").write_text("broken\n", encoding="utf-8")
        self.git("commit", "-qam", "break")
        target = self.git("rev-parse", "HEAD")
        forged = {"children": ["notice"], "receipt": self.forge(target, "notice")}
        result = self.query(target, [forged])
        self.assertEqual((result["status"], self.states(result)), ("incomplete", ["result_unconfirmed"]))
        self.assertEqual(self.of(result, "notice")["requirements"][0]["criteria"][0]["checks"][0],
                         {"id": "notice-sent", "child": "passed", "integration": "unconfirmed",
                          "reason": "integrity_only"})
        self.assertEqual(result["requirements"][0]["evidence_labels"], ["integrity_only"])
        self.assertIn("[integrity_only]", result["summary"][1])
        # The run on this computer decides, whichever is given first.
        real = self.verify_at(target, only=self.used)
        for given in ([real, forged], [forged, real]):
            self.assertEqual(self.states(self.query(target, given)), ["integration_check_failed"])
        (self.root / "notice.html").write_text("sent\n", encoding="utf-8")
        self.git("commit", "-qam", "repair")
        target = self.git("rev-parse", "HEAD")
        real = self.verify_at(target, only=self.used)
        forged = {"children": ["notice"], "receipt": self.forge(target, "notice")}
        for given in ([real, forged], [forged, real]):
            result = self.query(target, given)
            self.assertEqual((result["status"], result["requirements"][0]["evidence_labels"]), ("complete", []))

    def test_a_joint_check_needs_a_result_of_these_children(self):
        target = self.only_notice()
        verified = self.verify_at(target, only=self.used)
        self.assertEqual(self.query(target, [verified])["status"], "complete")
        digests = {delivery.create_receipt(self.factory.repo, self.factory.store, self.runs["notice"][0])[
            "identity"]["recipe_sha256"], self.factory.store.get_artifact(verified, "preview")["recipe_digest"]}
        self.decide("joint", "\n".join(
            f"結合検査: {self.c} notice-sent {digest} example/shop#14" for digest in digests))

        def ask(children=("notice",), **identity):
            receipt = self.forge(target, "notice", **identity)
            result = self.query(target, [verified, {"children": list(children), "receipt": receipt}], joint_checks=[
                {"id": "notice-sent", "recipe_sha256": receipt["identity"]["recipe_sha256"],
                 "requirements": [self.c], "confirmation": "joint"}])
            joint, = result["joint_checks"]
            self.assertEqual(result["requirements"][0]["evidence_labels"],
                             ["integrity_only"] if joint["integration"] == "unconfirmed" else [])
            return joint["integration"], joint["reason"], result["status"], self.states(result)[0]

        self.assertEqual(ask(repository="evil/other"),
                         ("pending", "other_repository", "incomplete", "reverification_pending"))
        self.assertEqual(ask(children=()),
                         ("pending", "not_attributed_to_children", "incomplete", "reverification_pending"))
        self.assertEqual(ask(), ("unconfirmed", "integrity_only", "incomplete", "result_unconfirmed"))
        digest = self.factory.store.get_artifact(verified, "preview")["recipe_digest"]
        genuine = [{"id": "notice-sent", "recipe_sha256": digest, "requirements": [self.c], "confirmation": "joint"}]
        self.assertEqual(self.query(target, [verified], joint_checks=genuine)["status"], "complete")

    def test_children_that_share_a_requirement_need_a_joint_check_or_a_decision(self):
        self.split = {"request": "- 注文を取り消せるようにする", "issues": [
            {"id": "api", "covers": [self.a]}, {"id": "screen", "covers": [self.a]}]}
        target = self.merge(*self.children("api", "screen").values())
        self.used = {"api-cancel", "api-stop", "screen-cancel"}
        verified = self.verify_at(target, only=self.used)

        def ask(*waivers):
            self.extra = {"joint_checks_not_needed": list(waivers)}
            return self.query(target, [verified])

        waiver = {"requirement": self.a, "reason": "画面は操作を一つだけ呼ぶ", "confirmation": "no-joint"}
        for given in ((), (waiver,)):
            result = ask(*given)
            self.assertEqual((result["status"], self.states(result)), ("incomplete", ["joint_check_missing"]))
            self.assertEqual(result["requirements"][0]["children"], {"api": "met", "screen": "met"})
            self.assertIn("Declare a joint check", result["requirements"][0]["next_check"])
            self.assertIn("joint_check_missing", result["summary"][1])
        # An exclusion decision for the same requirement is a different statement.
        self.decide("no-joint", f"対象外: {self.a}")
        self.assertEqual(self.states(ask(waiver)), ["joint_check_missing"])
        reason = lambda result: result["requirements"][0]["not_covered_by_checks"]["reason"]
        self.assertEqual(reason(ask(waiver)), "decision_missing")
        for ident, line in (("nobody", ""), ("one", " example/shop#11"), ("wrong", " example/shop#11 example/shop#120"),
                            ("two-lines", f" example/shop#11\n結合検査不要: {self.a} example/shop#12")):
            self.decide(ident, f"結合検査不要: {self.a}{line}")
            result = ask(dict(waiver, confirmation=ident))
            self.assertEqual((self.states(result), reason(result)),
                             (["joint_check_missing"], "decision_does_not_name_children"))
        self.assertIn("(decision_does_not_name_children)", result["summary"][2])
        self.assertEqual(self.advised(result, "joint_checks_not_needed"),
                         f"no joint check: {self.a} example/shop#11 example/shop#12")
        self.decide("approved", f"結合検査不要: {self.a} example/shop#11 example/shop#12")
        waiver["confirmation"] = "approved"
        self.assertEqual(self.states(ask(dict(waiver, reason=" "))), ["joint_check_missing"])
        result = ask(waiver)
        self.assertEqual((result["status"], self.states(result)), ("complete", ["met"]))
        self.assertIn("a person decided that no joint check is needed", result["summary"][2])
        for bad in ([waiver, waiver], [dict(waiver, requirement="req-000000000000")]):
            with self.assertRaises(ValueError):
                ask(*bad)

        # The decision was about two children. A third one needs a new decision.
        two = dict(self.runs)
        self.git("checkout", "-q", "main")
        third = self.children("ship")["ship"]
        self.runs = two | self.runs
        self.split["issues"].append({"id": "ship", "covers": [self.a]})
        target = self.merge(third)
        self.used |= {"ship-stop"}
        verified = self.verify_at(target, only=self.used)
        result = ask(waiver)
        self.assertEqual((result["status"], self.states(result), reason(result)),
                         ("incomplete", ["joint_check_missing"], "decision_does_not_name_children"))
        self.assertEqual(set(result["requirements"][0]["children"].values()), {"met"})

    def test_an_own_check_of_a_child_is_no_joint_check(self):
        self.split = {"request": "- 注文を取り消せるようにする", "issues": [
            {"id": "api", "covers": [self.a]}, {"id": "screen", "covers": [self.a]}, {"id": "notice", "covers": []}]}
        self.extra = {}
        target = self.merge(*self.children("api", "screen", "notice").values())
        copied = check("journey", "screen.html", "cancel", compare=True)
        flow = check("flow", "screen.html", "base", compare=True)
        self.assertNotIn("base", self.git("show", target + ":screen.html"))
        real = check("flow", "ship.html", "base", compare=True)
        used = {"api-cancel", "api-stop", "screen-cancel", "notice-sent"}
        good = self.verify_at(target, copied, real, only=used)
        digest = self.factory.store.get_artifact(good, "preview")["recipe_digest"]

        def ask(ident, **fields):
            result = self.query(target, [good], joint_checks=[
                {"id": ident, "recipe_sha256": digest, "requirements": [self.a], **fields}])
            return result, result["requirements"][0]["joint_checks"][0]

        # One child's own check, a check of a child that does not cover this, and a renamed copy.
        for ident, owner in (("api-cancel", "api"), ("notice-sent", "notice"), ("journey", "screen")):
            result, joint = ask(ident)
            self.assertEqual((result["status"], self.states(result), joint["belongs_to"], joint["refused"]),
                             ("incomplete", ["joint_check_missing"], [owner], "decision_missing"))
            self.assertIn(f"joint check {ident} is refused", result["summary"][2])
        line = f"結合検査: {self.a} journey {digest}"
        self.decide("partly", line + " example/shop#11")
        self.assertEqual(ask("journey", confirmation="partly")[1]["refused"], "decision_does_not_name_children")
        self.decide("waiver", f"結合検査不要: {self.a} journey {digest} example/shop#11 example/shop#12")
        self.assertEqual(ask("journey", confirmation="waiver")[1]["refused"], "decision_missing")
        advised = self.advised(ask("journey")[0], "name in confirmation of this joint_checks entry")
        self.assertEqual(advised, f"joint check: {self.a} journey {digest} example/shop#11 example/shop#12")
        self.decide("whole", advised)
        self.assertEqual(ask("api-cancel", confirmation="whole")[1]["refused"], "decision_missing")
        for ident, fields in (("journey", {"confirmation": "whole"}), ("flow", {})):
            result, joint = ask(ident, **fields)
            self.assertEqual((result["status"], joint["refused"]), ("complete", None))
            self.assertIn(f"joint check {ident} is accepted (passed)", result["summary"][2])

        # Failures that the query leaves out. The first two only share a name with a used check.
        renamed = check("api-cancel", "orders.html", "never", compare=True)
        other = self.verify_at(target, flow, renamed, number=91, only=used - {"api-cancel"})
        again = self.verify_at(target, real, number=92, only=used)
        result, joint = ask("flow")
        self.assertEqual((result["status"], joint["integration"]), ("complete", "passed"))
        self.assertEqual(result["local_failures"], [
            {"run_id": other, "check_id": ident, "bound_as": "baseline", "same_check": False}
            for ident in ("api-cancel", "flow")])
        self.assertIn(other, result["summary"][-1])
        self.assertTrue(result["summary"][0].endswith(" [2 unlisted local failures]"))
        with patch.object(split_trace, "MAX_LOCAL_FAILURES", 1):
            cut, _joint = ask("flow")
        self.assertEqual((len(cut["local_failures"]), cut["omitted_local_failures"], cut["summary"][-1]),
                         (1, 1, "1 more local failures are not shown."))
        # A run without a database, a linked one and a damaged one cannot be read.
        runs = self.factory.store.runs_dir
        (runs / ("0" * 32)).mkdir()
        (runs / ("1" * 32)).symlink_to(runs / good, target_is_directory=True)
        (runs / ("2" * 32)).mkdir()
        (runs / ("2" * 32) / "state.sqlite3").write_bytes(b"not a database")
        partial, _joint = ask("flow")
        self.assertEqual((result["unreadable_local_runs"], partial["unreadable_local_runs"]), (0, 3))
        self.assertNotIn("could not be read", " ".join(result["summary"]))
        self.assertIn("3 local runs could not be read", partial["summary"][-1])
        original = Store.load

        def failing(run_id, ident):
            def load(store, name):
                state = original(store, name)
                for row in state["checks"].get("verify", []) if name == run_id else ():
                    if row["id"] == "test:" + ident:
                        row["baseline_passed"] = False
                return state
            with patch.object(Store, "load", load):
                return ask("flow")

        result, _joint = failing(other, "screen-cancel")
        self.assertEqual((result["status"], self.states(result)), ("incomplete", ["integration_check_failed"]))
        self.assertEqual(self.of(result, "screen")["requirements"][0]["criteria"][0]["checks"][0]["reason"],
                         "local_run_not_named_in_query")
        self.assertEqual([(f["check_id"], f["same_check"]) for f in result["local_failures"]],
                         [("screen-cancel", True), ("api-cancel", False), ("flow", False)])
        # Another recipe with the same joint check counts as well.
        result, joint = failing(again, "flow")
        self.assertEqual((result["status"], joint["integration"], joint["reason"]),
                         ("incomplete", "failed", "local_run_not_named_in_query"))

    def test_a_renamed_own_check_is_found_through_receipts_and_assets(self):
        self.split = {"request": "- 取り消しを通知する", "issues": [{"id": "notice", "covers": [self.c]}]}
        self.extra = {}
        own = check("notice-sent", "notice.html", "sent", compare=True)
        copied = check("copy", "notice.html", "sent", compare=True)
        needs = {"REQ-001": ["notice-sent"]}
        self.runs = {"notice": self.execute(14, "notice.html", "sent\n", needs, own)}
        run_id, commit = self.runs["notice"]
        self.git("merge", "-q", "--ff-only", commit)
        self.factory.materialize_issue(run_id)
        self.git("commit", "-qm", "asset")
        head = self.git("rev-parse", "HEAD")

        def ask(target, verified, run, given):
            digest = self.factory.store.get_artifact(run, "preview")["recipe_digest"]
            self.query(target, [verified] + given, joint_checks=[
                {"id": "copy", "recipe_sha256": digest, "requirements": [self.c]}])
            if given:
                del self.payload["children"][0]["run_id"]  # leaves the unsigned asset, which names no definition
            result = split_trace.run(Repository(self.root), self.payload)
            # An asset records no image, so a run alone does not show that the same check ran.
            self.assertEqual(self.of(result, "notice")["status"], "result_unconfirmed" if given else "met")
            self.assertEqual((result["status"], result["joint_checks"][0]["integration"],
                              result["joint_checks"][0]["belongs_to"]), ("incomplete", "passed", ["notice"]))

        last, target = self.execute(90, "notice.html", "sent again\n", needs, own, copied, revision=head)
        receipt = delivery.create_receipt(self.factory.repo, self.factory.store, last)
        ask(target, {"children": ["notice"], "receipt": receipt}, last, [])
        same, _ = self.execute(91, "notice.html", "sent twice\n", needs, own, revision=head)
        other, _ = self.execute(92, "notice.html", "sent thrice\n", needs, own, copied, revision=head)
        ask(head, same, other, [other])

        # An asset alone does not tell the command, so a failure under the same ID counts.
        def failing(store, name, _load=Store.load):
            state = _load(store, name)
            for row in state["checks"].get("verify", []) if name == other else ():
                if row["id"] == "test:notice-sent":
                    row["baseline_passed"] = False
            return state
        self.query(head)
        del self.payload["children"][0]["run_id"]
        with patch.object(Store, "load", failing):
            result = split_trace.run(Repository(self.root), self.payload)
        self.assertEqual((self.states(result), result["local_failures"][0]["same_check"]),
                         (["integration_check_failed"], True))

    def test_other_metadata_or_time_limit_does_not_hide_a_copied_check(self):
        self.split = {"request": "- 取り消しを通知する", "issues": [{"id": "notice", "covers": [self.c]}]}
        self.extra = {}
        target = self.merge(*self.children("notice").values())
        plain = check("copy", "notice.html", "sent", compare=True)
        copies = [check("copy-red", "notice.html", "sent", category="red_team", compare=True),
                  check("copy-static", "notice.html", "sent", category="static", compare=True),
                  dict(plain, id="copy-time", timeout_seconds=7),
                  dict(plain, id="copy-diagnostic", diagnostic_ids=["format_mismatch"]),
                  dict(plain, id="copy-contract", acceptance_contract={
                      "path": "notice.html", "expected_format": "text", "properties": ["sent-shown"]})]
        real = check("flow", "ship.html", "base", category="red_team", compare=True)
        verified = self.verify_at(target, *copies, real, only={"notice-sent"})
        digest = self.factory.store.get_artifact(verified, "preview")["recipe_digest"]
        for item in [*copies, real]:
            with self.subTest(check=item["id"]):
                result = self.query(target, [verified], joint_checks=[
                    {"id": item["id"], "recipe_sha256": digest, "requirements": [self.c]}])
                joint, = result["joint_checks"]
                self.assertEqual((joint["integration"], joint["belongs_to"], result["status"]),
                                 ("passed", [], "complete") if item is real else ("passed", ["notice"], "incomplete"))
        # A copy that starts the preview in another way is still the same command.
        with patch.object(self, "recipe", lambda *checks: dict(type(self).recipe(*checks), health_path="/other")):
            moved = self.verify_at(target, plain, number=91, only={"notice-sent"})
        digest = self.factory.store.get_artifact(moved, "preview")["recipe_digest"]
        result = self.query(target, [verified, moved], joint_checks=[
            {"id": "copy", "recipe_sha256": digest, "requirements": [self.c]}])
        self.assertEqual((result["joint_checks"][0]["belongs_to"], result["status"]), (["notice"], "incomplete"))
        # The category only labels a result, so it does not make the child's own check another one.
        labelled = self.verify_at(target, check("notice-sent", "notice.html", "sent", category="red_team", compare=True),
                                  number=92, only=set())
        self.assertEqual(self.query(target, [labelled])["status"], "complete")
        # A result with another time limit or start command does not stand in for the child's own check.
        self.assertEqual(self.states(self.query(target, [moved])), ["reverification_pending"])

    def test_a_rebuilt_image_needs_a_new_check_or_a_decision(self):
        old, new = SnapshotDeployment.image, "sha256:" + "b" * 64
        target = self.only_notice()
        same = self.verify_at(target, only=self.used)
        with patch.object(SnapshotDeployment, "image", new):
            rebuilt = self.verify_at(target, number=91, only=self.used)
        digests = {self.factory.store.get_artifact(r, "preview")["recipe_digest"] for r in (same, rebuilt)}
        self.assertEqual(len(digests), 1)

        def ask(*runs, **fields):
            self.query(target, list(runs))
            self.payload["children"][0].update(fields)
            result = split_trace.run(Repository(self.root), self.payload)
            row = self.of(result, "notice")["requirements"][0]["criteria"][0]["checks"][0]
            return result, (result["status"], self.states(result)[0], row["integration"], row["reason"])

        blocked = ("incomplete", "result_unconfirmed", "unconfirmed", "image_differs")
        result, seen = ask(rebuilt)
        self.assertEqual(seen, blocked)
        self.assertTrue(result["summary"][0].endswith("[image_differs]"))
        self.assertEqual(self.of(result, "notice")["image_differences"], [
            {"run_id": rebuilt, "child": old, "integration": new, "approved": False}])
        self.assertEqual(result["verifications"][0]["image_id"], new)
        line, = [text for text in result["summary"] if old in text]
        for part in (new, "image_confirmation", f"example/shop#14 {old} {new}"):
            self.assertIn(part, line)
        # One result in the child's own image is enough, in either order.
        for runs in ((rebuilt, same), (same, rebuilt)):
            result, seen = ask(*runs)
            self.assertEqual(seen, ("complete", "met", "passed", "baseline"))
            self.assertEqual(self.of(result, "notice")["image_differences"], [])
        # An honest rebuild goes on with a decision that names the issue and both images.
        for ident, text in (("other-issue", f"イメージ更新: example/shop#1 {old} {new}"),
                            ("other-image", f"イメージ更新: example/shop#14 {old} sha256:{'c' * 64}"),
                            ("other-child", f"イメージ更新: example/shop#14 sha256:{'c' * 64} {new}"),
                            ("no-word", f"example/shop#14 {old} {new}")):
            self.decide(ident, text)
            self.assertEqual(ask(rebuilt, image_confirmation=ident)[1], blocked)
        self.decide("rebuild", f"イメージ更新: example/shop#14 {old} {new}")
        result, seen = ask(rebuilt, image_confirmation="rebuild")
        self.assertEqual(seen, ("complete", "met", "passed", "image_change_approved"))
        self.assertTrue(result["summary"][0].endswith("[image_change_approved]"))
        # A failure counts in any image, given or not.
        original = Store.load

        def load(store, name):
            state = original(store, name)
            for row in state["checks"].get("verify", []) if name == rebuilt else ():
                if row["id"] == "test:notice-sent":
                    row["baseline_passed"] = False
            return state
        with patch.object(Store, "load", load):
            for runs in ((same,), (same, rebuilt)):
                self.assertEqual(ask(*runs)[1][:3], ("incomplete", "integration_check_failed", "failed"))

    @staticmethod
    def advised(result, field):
        """Return the decision line that the summary prints for a field."""
        line, = {text.split('with the line "')[1].split('"')[0] for text in result["summary"]
                 if field in text and 'with the line "' in text}
        return line

    def test_a_failure_of_the_same_command_counts_until_a_person_explains_it(self):
        target = self.only_notice()
        good = self.verify_at(target, only=self.used)
        own = self.checks(compare=True)["notice-sent"]
        original, plain = Store.load, type(self).recipe

        def ask(bad, ident, *runs, **extra):
            def load(store, name):
                state = original(store, name)
                for row in state["checks"].get("verify", []) if name == bad else ():
                    if row["id"] == "test:" + ident:
                        row["baseline_passed"] = False
                return state
            with patch.object(Store, "load", load):
                return self.query(target, list(runs), **extra)

        variants = {"other image name": (own, {"image": "registry.example/other:1"}),
                    "other start setting": (own, {"health_path": "/other"}),
                    "other time limit": (dict(own, timeout_seconds=7), {}),
                    "other name": (dict(own, id="renamed"), {})}
        for number, (name, (used, settings)) in enumerate(variants.items(), 93):
            with self.subTest(variant=name):
                with patch.object(self, "recipe", lambda *checks: dict(plain(*checks), **settings)):
                    bad = self.verify_at(target, used, number=number, only=set())
                self.assertEqual(self.query(target, [good])["status"], "complete")
                for runs in ((good,), (good, bad), (bad, good)):
                    result = ask(bad, used["id"], *runs)
                    self.assertEqual((result["status"], self.states(result), result["unexplained_failures"]),
                                     ("incomplete", ["integration_check_failed"], []))
                result = ask(bad, used["id"], good)
                self.assertEqual(result["local_failures"], [
                    {"run_id": bad, "check_id": used["id"], "bound_as": "baseline", "same_check": True}])
                self.assertNotIn("only shown", " ".join(result["summary"]))

        # A decision names the run and the check. The line comes from the summary.
        line = self.advised(result, "failure_confirmations")
        self.assertEqual(line, f"failure reviewed: {bad} renamed")
        entry = {"run_id": bad, "check_id": "renamed", "confirmation": "reviewed"}
        for ident, text in (("other-run", f"failure reviewed: {good} renamed"),
                            ("other-check", f"failure reviewed: {bad} notice-sent"), ("no-word", f"{bad} renamed")):
            self.decide(ident, text)
            result = ask(bad, "renamed", good, failure_confirmations=[dict(entry, confirmation=ident)])
            self.assertEqual((result["status"], result["reviewed_failures"]), ("incomplete", []))
        self.decide("reviewed", line)
        for runs in ((good,), (good, bad), (good, bad, bad)):
            result = ask(bad, "renamed", *runs, failure_confirmations=[entry])
            self.assertEqual((result["status"], result["reviewed_failures"]), ("complete", [entry]))
            self.assertTrue(result["summary"][0].endswith("[1 reviewed failure]"))
            self.assertIn("A person reviewed this failure (reviewed)", result["summary"][-1])
        # The explanation is no success.
        result = ask(bad, "renamed", failure_confirmations=[entry])
        self.assertEqual((result["status"], self.states(result)), ("incomplete", ["reverification_pending"]))
        for broken in ({"run_id": bad}, dict(entry, check_id=3)):
            with self.assertRaises(ValueError):
                ask(bad, "renamed", failure_confirmations=[broken])

    def test_a_failure_before_a_passing_retry_of_the_same_run_still_counts(self):
        self.only_notice()
        plain = SnapshotDeployment._run_checks

        def broken(deployment, checks):
            return [dict(row, passed=False, exit_code=1) if row["id"] == "notice-sent" else row
                    for row in plain(deployment, checks)]

        own = self.checks()["notice-sent"]
        with patch.object(SnapshotDeployment, "_run_checks", broken):
            run_id, commit = self.execute(14, "notice.html", "sent\n", {"REQ-001": ["notice-sent"]}, own)
        self.runs["notice"] = (run_id, commit)
        self.factory.run_stage(run_id, "verify", retry_reason="environment_recovered")
        state = self.factory.store.load(run_id)
        self.assertEqual([h["status"] for h in state["stages"]["verify"]["history"]], ["blocked", "passed"])

        entry = {"run_id": run_id, "check_id": "notice-sent", "confirmation": "reviewed"}
        for runs in ((), (run_id,)):
            result = self.query(commit, runs)
            self.assertEqual((result["status"], self.states(result)), ("incomplete", ["integration_check_failed"]))
            self.assertEqual(self.advised(result, "failure_confirmations"), f"failure reviewed: {run_id} notice-sent")
            self.assertEqual(result["unrecorded_attempts"], [])
        self.decide("reviewed", f"failure reviewed: {run_id} notice-sent")
        for runs in ((), (run_id,)):
            result = self.query(commit, runs, failure_confirmations=[entry])
            self.assertEqual((result["status"], result["reviewed_failures"], result["local_failures"]),
                             ("complete", [entry], []))

        original = Store.load

        def ask(change, *runs):
            def load(store, name):
                state = original(store, name)
                if name == run_id:
                    change(state["stages"]["verify"]["history"], state)
                return state
            with patch.object(Store, "load", load):
                return self.query(commit, runs)

        def interrupted(history, state):
            """The retry stopped before it saved a result."""
            history[-1] = {"attempt": 2, "status": "interrupted", "prerequisites": history[-1]["prerequisites"]}
            state["stages"]["verify"]["status"] = "interrupted"
            state["checks"].pop("verify")
        result = ask(interrupted, run_id)
        self.assertEqual((result["unexplained_failures"], result["unrecorded_attempts"]), (
            [{"run_id": run_id, "check_id": "notice-sent"}], [{"run_id": run_id, "attempts": 1}]))

        # What an attempt did not save is said, not guessed.
        gap = [{"run_id": run_id, "attempts": 1}]
        cases = {
            "old record": (lambda h, _s: h[0].pop("failed_check_ids"), gap),
            "full list": (lambda h, _s: h[0].update(failed_check_ids=[f"runtime-{n}" for n in range(10)]), gap),
            "other preview of the same code": (lambda h, _s: h[0]["prerequisites"].update(preview="0" * 64), gap),
            "other code": (lambda h, _s: h[0]["prerequisites"].update(preview="0" * 64, implement="0" * 64), []),
            "other check": (lambda h, _s: h[0].update(failed_check_ids=["runtime"]), [])}
        for name, (change, expected) in cases.items():
            with self.subTest(case=name):
                result = ask(change)
                self.assertEqual((result["status"], result["unrecorded_attempts"]), ("complete", expected))
                self.assertEqual("did not save every check result" in " ".join(result["summary"]), bool(expected))

    def test_a_retried_run_does_not_know_its_earlier_results_on_the_base_commit(self):
        target = self.only_notice()
        plain = SnapshotDeployment._run_checks

        def broken(deployment, checks):
            return [dict(row, passed=False, exit_code=1) if row["id"] in {"report-page", "notice-sent"} else row
                    for row in plain(deployment, checks)]

        with patch.object(SnapshotDeployment, "_run_checks", broken):
            retried = self.verify_at(target, only=self.used)
        self.factory.run_stage(retried, "verify", retry_reason="environment_recovered")
        good = self.verify_at(target, number=91, only=self.used)
        # Its failure on the base commit was not saved. Named or not, the query says so.
        for runs in ((retried,), (good,)):
            result = self.query(target, runs)
            self.assertEqual((result["status"], result["unrecorded_attempts"]),
                             ("complete", [{"run_id": retried, "attempts": 1}]))
            self.assertTrue(result["summary"][0].endswith(" [1 attempt without saved results]"))
            self.assertIn("1 other verification attempt at this commit did not", " ".join(result["summary"]))
            self.assertIn(retried, " ".join(result["summary"]))
        original = Store.load

        def load(store, name):
            state = original(store, name)
            history = state["stages"]["verify"]["history"]
            if name == retried:
                history.insert(0, dict(history[0]))
            return state
        with patch.object(Store, "load", load):
            result = self.query(target, [good])
        self.assertTrue(result["summary"][0].endswith(" [2 attempts without saved results]"))
        self.assertIn("2 other verification attempts at this commit did not", " ".join(result["summary"]))

        # On its own candidate both failures are known. After the review, the pass of the retry counts.
        candidate = Store(Repository(self.root).state_dir).get_artifact(retried, "preview")["commit"]
        result = self.query(candidate, [retried])
        self.assertEqual((result["status"], self.states(result)), ("incomplete", ["integration_check_failed"]))
        self.assertEqual(result["unexplained_failures"], [{"run_id": retried, "check_id": "report-page"}])
        self.decide("reviewed", f"failure reviewed: {retried} notice-sent\nfailure reviewed: {retried} report-page")
        entries = [{"run_id": retried, "check_id": i, "confirmation": "reviewed"} for i in ("notice-sent", "report-page")]
        self.assertEqual(self.query(candidate, [retried], failure_confirmations=entries[1:])["status"], "incomplete")
        self.assertEqual(self.query(candidate, [retried], failure_confirmations=entries)["status"], "complete")

    def test_a_retry_of_a_later_issue_that_never_checked_the_base_commit_is_not_mentioned(self):
        target = self.only_notice()
        good = self.verify_at(target, only=self.used)
        plain = SnapshotDeployment._run_checks

        def broken(deployment, checks):
            return [dict(row, passed=False, exit_code=1) if row["id"] == "report-page" else row
                    for row in plain(deployment, checks)]

        with patch.object(SnapshotDeployment, "_run_checks", broken):
            later = self.verify_at(target, number=91, only=set())
        self.factory.run_stage(later, "verify", retry_reason="environment_recovered")
        original = Store.load

        def ask(**before):
            """Let the first attempt have started from other artifacts."""
            def load(store, name):
                state = original(store, name)
                if name == later:
                    state["stages"]["verify"]["history"][0]["prerequisites"].update(before)
                return state
            with patch.object(Store, "load", load):
                return self.query(target, [good])

        # The specification fixes the recipe, so a new candidate of the same one changes nothing.
        for before in ({}, {"implement": "0" * 64, "preview": "0" * 64}):
            result = ask(**before)
            self.assertEqual((result["status"], result["unrecorded_attempts"]), ("complete", []))
            self.assertNotIn("attempt", " ".join(result["summary"]))
        # Under another specification the recipe is unknown.
        self.assertEqual(ask(spec="0" * 64)["unrecorded_attempts"], [{"run_id": later, "attempts": 1}])

    def test_evidence_without_an_image_is_never_taken_for_the_same_check(self):
        image = SnapshotDeployment.image
        target = self.only_notice()
        run_id, commit = self.runs["notice"]
        verified = self.verify_at(target, only=self.used)
        original = split_trace._artifact

        def ask(*without, **fields):
            """Read the runs in ``without`` as if they had recorded no image."""
            def artifact(store, name, stage):
                value = copy.deepcopy(original(store, name, stage))
                if stage == "preview" and name in without:
                    del value["health"]["image_id"]
                return value
            self.query(target, [verified])
            self.payload["children"][0].update(fields)
            with patch.object(split_trace, "_artifact", artifact):
                result = split_trace.run(Repository(self.root), self.payload)
            return result, (result["status"], self.states(result)[0], result["requirements"][0]["evidence_labels"])

        self.assertEqual(ask()[1], ("complete", "met", []))
        blocked = ("incomplete", "result_unconfirmed", ["image_unknown"])
        # Where no image is recorded, the child's commit or the run stands for it.
        for ident, without, text in (("child", (run_id,), f"{commit} {image}"),
                                     ("check", (verified,), f"{image} {verified}"),
                                     ("both", (run_id, verified), f"{commit} {verified}")):
            with self.subTest(without=ident):
                result, seen = ask(*without)
                self.assertEqual(seen, blocked)
                self.assertEqual(self.advised(result, "image_confirmation"), f"image change: example/shop#14 {text}")
                self.assertIn("records no image", " ".join(result["summary"]))
                self.assertNotIn("in image not", " ".join(result["summary"]))
                self.decide(ident, f"イメージ更新: example/shop#14 {text}")
                result, seen = ask(*without, image_confirmation=ident)
                self.assertEqual(seen, ("complete", "met", ["image_change_approved"]))
                self.assertIn("it is not recorded that both used the same image", " ".join(result["summary"]))

    def test_a_child_outside_every_requirement_still_blocks_completion(self):
        self.only_notice()
        target = self.git("rev-parse", "HEAD")
        verified = self.verify_at(target, only=self.used)
        self.assertEqual(self.query(target, [verified])["status"], "complete")
        self.split["issues"].append({"id": "extra", "covers": []})
        result = self.query(target, [verified])
        self.assertEqual((result["status"], self.states(result), self.of(result, "extra")["status"]),
                         ("incomplete", ["met"], "unassigned"))

    def test_only_accepted_results_count_from_a_run(self):
        """Change one saved fact of a genuine run at a time."""
        target = self.only_notice()
        blocked = self.verify_at(target, check("flow", "ship.html", "joined", compare=True), only=self.used)
        original = Store.load

        def ask(run_id, change):
            def load(store, ident):
                state = original(store, ident)
                if ident == run_id:
                    change(state)
                return state
            with patch.object(Store, "load", load):
                return self.query(target, [blocked])

        def outcome(change):
            result = ask(blocked, change)
            return result["verifications"][0]["status"], self.states(result)[0]

        self.assertEqual(outcome(lambda state: None), ("checks_failed", "met"))
        # The joint failure that nobody declared keeps the whole open by itself.
        result = self.query(target, [blocked])
        self.assertEqual((result["status"], result["unexplained_failures"]),
                         ("incomplete", [{"run_id": blocked, "check_id": "flow"}]))
        refused = ("not_approved", "reverification_pending")
        for verdict in ("FAIL", None):
            self.assertEqual(outcome(lambda s: s["reviews"]["verify"].update(reviewer_verdict=verdict)), refused)
        self.assertEqual(outcome(lambda s: s["checks"]["verify"].append({"id": "runtime", "passed": False})), refused)

        # The same check failed when it was repeated on the child's candidate.
        def repeated(state):
            rows = state["checks"]["verify"]
            self.assertTrue(next(r for r in rows if r["id"] == "test:notice-sent")["passed"])
            rows[:] = [r for r in rows if r["id"] != "regression:notice-sent"]
            rows.append({"id": "regression:notice-sent", "passed": False})
        result = ask(self.runs["notice"][0], repeated)
        self.assertEqual((self.states(result)[0], self.of(result, "notice")["failed_checks"]),
                         ("check_failed", ["notice-sent"]))

    def test_only_a_current_active_decision_counts(self):
        self.runs = {}
        text = f"対象外: {self.d}"

        def state(ident):
            self.split["exclusions"][0]["confirmation"] = ident
            return self.states(self.query(self.start))[3]

        self.decide("rule", text, kind="rule")
        self.assertEqual(state("rule"), "exclusion_unconfirmed")
        self.decide("taken-back", text)
        self.assertEqual(state("taken-back"), "excluded")
        node, = [n for n in domain_knowledge.committed(Repository(self.root))["nodes"] if n["id"] == "taken-back"]
        self.decide("taken-back", text, status="withdrawn", withdraw_sources=list(node["sources"]))
        self.assertEqual(state("taken-back"), "exclusion_unconfirmed")
        (self.root / "minutes.md").write_text(text + "\n", encoding="utf-8")
        self.git("add", "minutes.md")
        self.git("commit", "-qm", "minutes")
        self.decide("written", text, evidence={"path": "minutes.md", "start": 1, "end": 1, "quote": text})
        self.assertEqual(state("written"), "excluded")
        (self.root / "minutes.md").write_text("変更した\n", encoding="utf-8")
        self.git("commit", "-qam", "changed minutes")
        self.assertEqual(state("written"), "exclusion_unconfirmed")

    def test_drafts_come_straight_from_the_split_command(self):
        """The output of ``domain split`` is accepted, and a first query returns the draft digests."""
        plan = [{"id": f"issue-{n}", "title": f"変更{n}", "goal": "変更する", "acceptance": ["確認できる"],
                 "checks": ["確認する"], "out_of_scope": [], "depends_on": [], "covers": [ident]}
                for n, ident in enumerate(self.reqs[:3], 1)]
        reason = [{"requirement": self.d, "reason": "次の版で扱う"}]
        request = REQUEST + "\n## 目的\n- 誤発送を防ぐ\n## 範囲\n## 受け入れ条件\n"
        purpose = issue_refine._requirements(issue_refine._request(request))[-1]["id"]
        plan[0]["covers"].append(purpose)
        proposed = issue_refine.run(Repository(self.root), "split",
                                    {"request": request, "plan": plan, "exclusions": reason})
        self.assertEqual(proposed["status"], "proposed")
        result = split_trace.run(Repository(self.root), {"integration_commit": self.start, "split": {
            "request": request, "issues": proposed["issues"], "exclusions": reason}})
        self.assertEqual({r["id"]: r["status"] for r in result["requirements"]},
                         dict.fromkeys([*self.reqs[:3], purpose], "unassigned") | {self.d: "exclusion_unconfirmed"})
        self.assertEqual([c["draft_sha256"] for c in result["children"]],
                         [issue_refine._digest(i) for i in proposed["issues"]])

    def test_cli_query_changes_nothing(self):
        target = self.merge(*self.children("notice").values())
        self.query(target, [self.verify_at(target)])
        (self.root / "notice.html").write_text("dirty\n", encoding="utf-8")

        def snapshot():
            return {str(p.relative_to(self.base)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(self.base.rglob("*")) if p.is_file()}

        before = snapshot()
        command = [sys.executable, str(FACTORY), "domain", "integration", "--repo", str(self.root)]
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        done = subprocess.run(command, input=json.dumps(self.payload).encode(), capture_output=True, env=environment)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertEqual(self.states(json.loads(done.stdout))[2], "met")
        self.payload["integration_commit"] = "f" * 40
        failed = subprocess.run(command, input=json.dumps(self.payload).encode(), capture_output=True, env=environment)
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn("取り消し", failed.stderr.decode())
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
