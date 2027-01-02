"""Publishing a passed run: a fake gh on PATH and a local bare repository as GitHub."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_delivery
import test_workflow
from factory import cli, publish
from factory.sources import Repository
from factory.state import STAGES


RUN_ID = test_delivery.RUN_ID
REF = f"refs/heads/factory/{RUN_ID}"
TOKEN = "ghp_" + "x" * 36

FAKE_GH = '''
import json, subprocess, sys
from pathlib import Path
from urllib.parse import unquote

path = Path(__file__).with_name("gh-state.json")
state = json.loads(path.read_text())
args = sys.argv[1:]
body = sys.stdin.read() if "--input" in args else ""
import os
state["log"].append({"args": args, "body": body,
                     "env": sorted(set(os.environ) & {"GH_DEBUG", "DEBUG", "GH_HOST", "GH_REPO"})})

def refs():
    out = subprocess.run(["git", "--git-dir", state["bare"], "for-each-ref", "--format=%(refname) %(objectname)"],
                         capture_output=True, text=True, check=True).stdout
    return dict(line.split() for line in out.splitlines())

def done(value=None, code=0):
    path.write_text(json.dumps(state))
    if value is not None:
        print(json.dumps(value))
    if code:
        print("gh: failed with token " + state["token"], file=sys.stderr)
    raise SystemExit(code)

if args[:2] == ["auth", "status"]:
    done(code=0 if state["auth"] else 1)
if args[:2] == ["issue", "view"]:
    done(state["issue"])
if args[:3] != ["api", "--hostname", "github.com"]:
    done(code=2)
route = args[-1]
post = "POST" in args
prefix = "repos/" + state["repo"]["full_name"]
if route.casefold() == prefix.casefold():
    done(state["repo"])
rest = route[len(prefix) + 1:]
if rest.startswith("git/matching-refs/heads/"):
    wanted = "refs/heads/" + unquote(rest[len("git/matching-refs/heads/"):])
    if state.get("tip_fails_after_create") and state["pulls"]:
        done(code=1)
    done([{"ref": name, "object": {"sha": sha}} for name, sha in refs().items() if name.startswith(wanted)])
if rest.startswith("pulls?"):
    head = rest.split("head=")[1].split("&")[0].split(":", 1)[1]
    done([pull for pull in state["pulls"] if pull["head"]["ref"] == head])
if rest == "pulls" and post:
    if state.get("no_drafts") and json.loads(body)["draft"]:
        done({"message": "Draft pull requests are not supported in this repository."}, code=1)
    if state["fail_create"]:
        done(code=1)
    wanted = json.loads(body)
    number = len(state["pulls"]) + 1
    state["pulls"].append({
        "number": number, "state": "open", "draft": wanted["draft"], "title": wanted["title"],
        "body": wanted["body"], "html_url": "https://github.com/%s/pull/%d" % (state["repo"]["full_name"], number),
        "head": {"ref": wanted["head"], "sha": refs()["refs/heads/" + wanted["head"]],
                 "repo": {"full_name": state["repo"]["full_name"]}},
        "base": {"ref": wanted["base"]},
    })
    done(state["pulls"][-1])
if rest.startswith("pulls/"):
    pull = state["pulls"][int(rest.split("/")[1]) - 1]
    done({**pull, "base": {"ref": "tampered"}} if state.get("tamper") else pull)
done(code=1)
'''


class FakeGitHub:
    def __init__(self, case, root: Path, repo_root: Path, full_name: str):
        directory = root / "fake-bin"
        directory.mkdir()
        self.bare = root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.bare)], check=True)
        subprocess.run(
            ["git", "-C", str(repo_root), "push", "-q", str(self.bare), "main:refs/heads/main"],
            check=True, capture_output=True,
        )
        script = directory / "gh"
        script.write_text(f"#!{sys.executable}\n{FAKE_GH}", encoding="utf-8")
        script.chmod(0o755)
        self.path = directory / "gh-state.json"
        self.write({
            "bare": str(self.bare), "token": TOKEN, "auth": True, "fail_create": False, "pulls": [], "log": [],
            "repo": {"full_name": full_name, "default_branch": "main", "visibility": "private"},
            "issue": {},
        })
        for patcher in (
            patch.dict(os.environ, {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}),
            patch.object(publish, "_push_target", lambda _repository: (str(self.bare), "file")),
        ):
            patcher.start()
            case.addCleanup(patcher.stop)

    def read(self):
        return json.loads(self.path.read_text())

    def write(self, value):
        self.path.write_text(json.dumps(value))

    def set(self, **values):
        self.write({**self.read(), **values})

    def ref(self, name):
        result = subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "--verify", "-q", name],
            capture_output=True, text=True,
        )
        return result.stdout.strip() or None

    def update_ref(self, name, value):
        subprocess.run(["git", "--git-dir", str(self.bare), "update-ref", name, value], check=True)

    def move_main(self):
        git = ["git", "--git-dir", str(self.bare), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
        newer = subprocess.run(
            [*git, "commit-tree", "main^{tree}", "-p", "main", "-m", "newer"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.update_ref("refs/heads/main", newer)

    def receive(self, repo_root, commit):
        subprocess.run(
            ["git", "-C", str(repo_root), "push", "-q", str(self.bare), f"{commit}:refs/keep/object"],
            check=True, capture_output=True,
        )

    def posts(self):
        return [entry for entry in self.read()["log"] if "POST" in entry["args"]]


class Crash(BaseException):
    pass


class PublishTests(unittest.TestCase):
    def setUp(self):
        base = test_delivery.DeliveryTests("test_approved_snapshot_ignores_tmpdir_and_missing_copy_names_rebuild_action")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base
        self.state = base.state
        for stage in STAGES:
            self.state["stages"].setdefault(stage, {"status": "passed"})
            self.state["reviews"].setdefault(stage, {"verdict": "PASS", "notes": "SECRET REVIEW TEXT"})
        self.state["issue"] = {
            "number": 7, "title": "Fix @octocat greeting", "body": "ISSUE BODY TEXT",
            "url": "https://github.com/example/repo/issues/7", "state": "OPEN",
            "repository": "example/repo", "source_kind": "github_read_only",
        }
        self.repo = base.repo
        self.store = base.store
        self.github = FakeGitHub(self, Path(base.temporary.name), base.repo_root, "example/repo")
        self.shown = []

    def confirm(self, action, details=None):
        self.shown.append((action, details))

    def create(self, **options):
        options.setdefault("confirm", self.confirm)
        return publish.create_pr(self.repo, self.store, RUN_ID, **options)

    def refused(self, reason, **options):
        with self.assertRaises(publish.PublishError) as caught:
            self.create(**options)
        self.assertEqual(caught.exception.reason_code, reason, str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        return caught.exception

    def assert_nothing_published(self):
        self.assertIsNone(self.github.ref(REF))
        self.assertEqual(self.github.posts(), [])

    def test_creates_a_draft_once_and_a_rerun_returns_it(self):
        result = self.create()
        self.assertEqual(self.github.ref(REF), self.base.candidate_sha)
        self.assertEqual(
            (result["number"], result["draft"], result["existing"], result["base_moved"], result["base"]),
            (1, True, False, False, "main"),
        )
        [pull] = self.github.read()["pulls"]
        self.assertEqual(pull["title"], "Fix \uff20octocat greeting (#7)")
        body = pull["body"]
        self.assertTrue(body.startswith("Refs #7\n"))
        for expected in (RUN_ID, self.base.base_sha, self.base.candidate_sha, self.base.tree_sha,
                         "Change risk: medium", "recipe/index_regression: passed", "- report: PASS",
                         "Not merged by Factory; human review required."):
            self.assertIn(expected, body)
        for absent in ("SECRET REVIEW TEXT", "ISSUE BODY TEXT", str(self.repo.root), "@"):
            self.assertNotIn(absent, body)
        [(_, details)] = self.shown
        for expected in ("model-written code", "Repository: example/repo", "Visibility: private",
                         "M index.html", body, pull["title"], "Change risk: medium"):
            self.assertIn(expected, details)
        record = self.base.run_dir / publish.INTENT_FILE
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        again = self.create()
        self.assertEqual((again["number"], again["existing"]), (1, True))
        self.assertEqual(len(self.github.posts()), 1)
        self.assertEqual(len(self.shown), 1)  # returning an open pull request publishes nothing
        output = json.dumps([result, again]) + record.read_text() + details
        self.assertNotIn(TOKEN, output)
        for entry in self.github.read()["log"]:
            self.assertFalse({"DELETE", "PUT", "PATCH", "token"} & set(entry["args"]), entry)
            self.assertNotIn("merge", entry["args"][-1])

    def test_issue_title_is_made_inert(self):
        self.state["issue"]["title"] = (
            "[skip ci] Closes #3 and other/repo#4, GH-5, https://github.com/o/r/issues/6 ***NO_CI*** fixes")
        self.create()
        [pull] = self.github.read()["pulls"]
        self.assertEqual(
            pull["title"],
            "(skip ci) Closes \uff033 and other/repo\uff034, GH\u20115, (link) NO_CI fixes. (#7)",
        )

    def test_cut_title_never_ends_in_a_closing_keyword(self):
        issue = {**self.state["issue"]}
        titles = [
            whole[-length:]
            for whole in ("www.a " * 30 + "x" * 60 + " fix", "x" * 246 + " fixes more", "y" * 300 + " close")
            for length in range(238, 256)
        ]
        # Each link grows by one when it is made inert, so the keyword moves across the cut.
        titles += ["www.a " * 10 + "a" * n + " fixes" for n in range(150, 256)]
        for title in titles:
            issue["title"] = title
            text, _ = publish._title({"issue": issue}, None, "example/repo")
            self.assertLessEqual(len(text), 256)
            self.assertNotRegex(text, r"(?i)\b(close[sd]?|fix(es|ed)?|resolve[sd]?)\s*:? \(#7\)$")

    def test_issue_of_another_repository_is_not_referenced(self):
        self.state["issue"].update(repository="other/private", url="https://github.com/other/private/issues/7")
        self.refused("issue_repository_mismatch")
        self.assert_nothing_published()
        self.create(title="Chosen")
        self.assertNotIn("Refs", self.github.read()["pulls"][0]["body"])

    def test_change_during_the_confirmation_is_refused(self):
        def retitle(*_):
            self.state["issue"]["title"] = "Another"

        self.refused("changed_during_confirmation", confirm=retitle)
        self.assert_nothing_published()

    def test_gh_inside_the_repository_is_not_run(self):
        inside = self.base.repo_root / "tools"
        inside.mkdir()
        (inside / "gh").write_text("#!/bin/sh\nexit 0\n")
        (inside / "gh").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{inside}{os.pathsep}{os.environ['PATH']}"}):
            self.refused("gh_unavailable")

    def test_gh_does_not_get_debug_or_destination_variables(self):
        values = {"GH_DEBUG": "api", "DEBUG": "1", "GH_HOST": "example.invalid", "GH_REPO": "o/n"}
        with patch.dict(os.environ, values):
            self.create()
        self.assertEqual([entry["env"] for entry in self.github.read()["log"] if entry["env"]], [])

    def test_candidate_that_is_not_one_commit_on_the_base_is_refused(self):
        second = self.base._git_text(
            "commit-tree", self.base.tree_sha, "-p", self.base.candidate_sha, "-m", "second")
        self.base._git("update-ref", REF, second)
        self.base.artifacts["preview"]["commit"] = second
        self.refused("candidate_mismatch")
        self.assert_nothing_published()

    def test_secret_anywhere_in_the_body_is_refused(self):
        self.github.update_ref(f"refs/heads/{TOKEN}", self.base.base_sha)
        self.refused("secret_in_text", base=TOKEN)
        self.assert_nothing_published()

    def test_push_that_did_not_arrive_is_not_followed_by_a_pull_request(self):
        with patch.object(publish, "_push", lambda *_: None):
            self.refused("push_failed")
        self.assertEqual(self.github.posts(), [])

    def test_pull_request_that_reads_back_differently_is_refused(self):
        self.github.set(tamper=True)
        self.refused("pr_unverified")

    def test_failing_base_lookup_after_creation_is_not_an_error(self):
        self.github.set(tip_fails_after_create=True)
        with patch.object(publish, "_find_pull", lambda *_: None):
            self.assertIsNone(self.create()["base_moved"])

    def test_repository_without_drafts_is_finished_with_ready(self):
        self.github.set(no_drafts=True)
        self.assertIn("--ready", str(self.refused("draft_unsupported")))
        self.assertFalse(self.create(ready=True)["draft"])

    def test_old_git_is_refused(self):
        with patch.object(publish, "_MIN_GIT", (999, 0)):
            self.refused("git_too_old")
            with self.assertRaises(publish.PublishError):
                publish._push(self.repo, "example/repo", self.base.candidate_sha, REF)
        self.assert_nothing_published()

    def test_push_ignores_global_configuration(self):
        home = Path(self.base.temporary.name) / "home"
        home.mkdir()
        elsewhere = home / "elsewhere.git"
        subprocess.run(["git", "init", "--bare", "-q", str(elsewhere)], check=True)
        (home / ".gitconfig").write_text(f'[url "{elsewhere}"]\n\tinsteadOf = {self.github.bare}\n')
        with patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home)}):
            publish._push(self.repo, "example/repo", self.base.candidate_sha, REF)
        self.assertEqual(self.github.ref(REF), self.base.candidate_sha)

    def test_branch_recorded_for_something_else_or_a_foreign_record_is_refused(self):
        self.github.receive(self.base.repo_root, self.base.candidate_sha)
        self.github.update_ref(REF, self.base.candidate_sha)
        record = self.base.run_dir / publish.INTENT_FILE
        for repository, commit in (("other/repo", self.base.candidate_sha), ("example/repo", self.base.base_sha)):
            record.write_text(json.dumps(
                {"schema_version": 1, "run_id": RUN_ID, "repository": repository, "candidate_sha": commit}))
            self.refused("remote_ref_exists")
        record.write_text(json.dumps({
            "schema_version": 1, "run_id": "f" * 32, "repository": "example/repo",
            "candidate_sha": self.base.candidate_sha}))
        self.refused("record_invalid")

    def test_ready_base_and_title_options(self):
        self.github.update_ref("refs/heads/release", self.base.base_sha)
        result = self.create(ready=True, base="release", title="Operator title")
        self.assertFalse(result["draft"])
        [pull] = self.github.read()["pulls"]
        self.assertEqual((pull["title"], pull["base"]["ref"]), ("Operator title", "release"))

    def test_no_confirmation_means_no_push(self):
        def refuse(*_):
            raise cli.HumanConfirmationError("not confirmed")

        with self.assertRaises(cli.HumanConfirmationError):
            self.create(confirm=refuse)
        self.assert_nothing_published()
        self.assertFalse((self.base.run_dir / publish.INTENT_FILE).exists())
        with self.assertRaises(publish.PublishError):
            self.create(confirm=None)
        self.assert_nothing_published()

    def test_refuses_an_unfinished_or_self_host_run(self):
        cases = (
            ("stages_not_passed", lambda s: s["stages"]["report"].update(status="blocked")),
            ("stages_not_passed", lambda s: s["reviews"]["analyze"].update(verdict="BLOCK")),
            ("stages_not_passed", lambda s: s["reviews"].pop("requirements")),
            ("approval_missing", lambda s: s["approval_requirements"].append("report")),
            ("self_host_run", lambda s: s.update(self_host_scope={"paths": []})),
        )
        saved = json.dumps(self.state)
        for reason, change in cases:
            with self.subTest(reason=reason):
                change(self.state)
                self.refused(reason)
                self.state.clear()
                self.state.update(json.loads(saved))
        self.assert_nothing_published()

    def test_refuses_what_the_receipt_refuses(self):
        self.base._git("update-ref", REF, self.base.base_sha)
        with self.assertRaises(publish.delivery.DeliveryError) as caught:
            self.create()
        self.assertEqual(caught.exception.reason_code, "candidate_ref_changed")
        self.assert_nothing_published()

    def test_refuses_origin_and_gh_problems(self):
        self.github.set(auth=False)
        self.refused("gh_not_authenticated")
        self.github.set(auth=True, repo={"full_name": "other/repo", "default_branch": "main", "visibility": "public"})
        self.refused("github_request_failed")
        with patch.object(publish.shutil, "which", return_value=None):
            self.refused("gh_unavailable")
        self.base._git("config", "remote.origin.url", "https://gitlab.com/example/repo.git")
        with self.assertRaises(Exception):
            self.create()
        self.assert_nothing_published()

    def test_refuses_a_moved_or_missing_base(self):
        self.refused("base_missing", base="nope")
        self.refused("base_invalid", base="-x")
        self.github.move_main()
        self.refused("base_moved")
        self.assert_nothing_published()

    def test_base_that_moves_during_confirmation_or_after_the_check(self):
        def move(*_):
            self.github.move_main()

        self.refused("base_moved", confirm=move)
        self.assert_nothing_published()
        self.github.update_ref("refs/heads/main", self.base.base_sha)
        push = publish._push

        def push_then_move(*args):
            push(*args)
            move()

        with patch.object(publish, "_push", push_then_move):
            self.assertTrue(self.create()["base_moved"])

    def test_existing_remote_branch_is_never_overwritten(self):
        # An ancestor of the candidate: a plain push would fast-forward it.
        self.github.update_ref(REF, self.base.base_sha)
        self.refused("remote_ref_exists")
        self.github.receive(self.base.repo_root, self.base.candidate_sha)
        # The same commit, but this run never recorded that it would push it.
        self.github.update_ref(REF, self.base.candidate_sha)
        self.refused("remote_ref_exists")
        self.assertEqual(self.github.posts(), [])
        with self.assertRaises(publish.PublishError):
            publish._push(self.repo, "example/repo", self.base.base_sha, REF)
        self.assertEqual(self.github.ref(REF), self.base.candidate_sha)

    def test_push_ignores_repository_configuration_and_hooks(self):
        elsewhere = Path(self.base.temporary.name) / "elsewhere.git"
        subprocess.run(["git", "init", "--bare", "-q", str(elsewhere)], check=True)
        marker = Path(self.base.temporary.name) / "hook-ran"
        hook = self.base.repo_root / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        for key, value in (
            (f"url.{elsewhere}.insteadOf", str(self.github.bare)),
            (f"url.{elsewhere}.pushInsteadOf", str(self.github.bare)),
            ("remote.origin.pushurl", str(elsewhere)),
            ("protocol.allow", "never"),
        ):
            self.base._git("config", key, value)
        with patch.dict(os.environ, {"GIT_TRACE": str(marker), "GIT_CONFIG_PARAMETERS": "'protocol.allow'='never'"}):
            publish._push(self.repo, "example/repo", self.base.candidate_sha, REF)
        self.assertEqual(self.github.ref(REF), self.base.candidate_sha)
        self.assertFalse(marker.exists())
        refs = subprocess.run(["git", "--git-dir", str(elsewhere), "for-each-ref"], capture_output=True, check=True)
        self.assertEqual(refs.stdout, b"")

    def test_push_command_has_no_force_or_delete(self):
        calls = []
        real = subprocess.run

        def record(args, **kwargs):
            calls.append(list(args))
            return real(args, **kwargs)

        with patch.object(publish.subprocess, "run", record):
            self.create()
        [push] = [args for args in calls if args[0] == "git" and "push" in args]
        self.assertFalse({"--force", "-f", "--delete", "--mirror", "--all"} & set(push))
        self.assertFalse(any(arg.startswith("+") or arg.startswith(":") for arg in push))
        self.assertIn(f"--force-with-lease={REF}:", push)  # create only
        self.assertIn("credential.helper=", push)
        self.assertIn("http.followRedirects=false", push)
        self.assertIn("http.sslVerify=true", push)
        self.assertTrue(any(arg.endswith(" auth git-credential") for arg in push))

    def test_resumes_after_each_crash_point(self):
        write = publish._write_record
        push = publish._push
        api = publish._api

        def crash_before_intent(*_):
            raise Crash

        def crash_before_push(*_):
            raise Crash

        def crash_after_push(*args):
            push(*args)
            raise Crash

        def crash_after_create(repo, route, **kwargs):
            value = api(repo, route, **kwargs)
            if "post" in kwargs:
                raise Crash
            return value

        for name, replacement in (
            ("_write_record", crash_before_intent), ("_push", crash_before_push),
            ("_push", crash_after_push), ("_api", crash_after_create),
        ):
            with self.subTest(replacement=replacement.__name__):
                with patch.object(publish, name, replacement), self.assertRaises(Crash):
                    self.create()
        self.assertIs(publish._write_record, write)
        result = self.create()
        self.assertEqual((result["number"], result["existing"]), (1, True))
        self.assertEqual(len(self.github.read()["pulls"]), 1)

    def test_resume_after_a_failed_create_skips_the_push(self):
        self.github.set(fail_create=True)
        self.refused("pr_create_failed")
        self.github.set(fail_create=False)
        with patch.object(publish, "_push", side_effect=AssertionError("pushed twice")):
            self.assertFalse(self.create()["existing"])

    def test_closed_or_different_pull_request_is_refused(self):
        self.create()
        pulls = self.github.read()["pulls"]
        pulls[0]["state"] = "closed"
        self.github.set(pulls=pulls)
        self.refused("pr_closed")
        pulls[0]["state"] = "open"
        pulls[0]["base"]["ref"] = "other"
        self.github.set(pulls=pulls)
        self.refused("pr_mismatch")
        self.assertEqual(len(self.github.posts()), 1)

    def test_title_rules(self):
        self.state["issue"]["source_kind"] = "fixture"
        self.refused("title_required")
        result = self.create(title="Chosen title @team")
        [pull] = self.github.read()["pulls"]
        self.assertEqual(pull["title"], "Chosen title \uff20team")
        self.assertNotIn("Refs", pull["body"])
        self.assertNotIn("greeting", pull["body"] + pull["title"])
        self.assertEqual(result["number"], 1)

    def test_secret_in_title_is_refused(self):
        self.refused("secret_in_text", title=f"token {TOKEN}")
        self.state["issue"]["title"] = f"Use {TOKEN}"
        self.refused("secret_in_text")
        self.refused("title_invalid", title=" ")
        self.assert_nothing_published()
        self.assertEqual(self.shown, [])

    def run_cli(self, *args, confirm):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(cli, "Repository", return_value=self.repo),
            patch.object(cli, "Store", return_value=self.store),
            patch.object(cli, "confirm_on_terminal", confirm),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["delivery", "pr-create", "--repo", str(self.repo.root), "--run", RUN_ID, *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli(self):
        def refuse(*_):
            raise cli.HumanConfirmationError("not confirmed")

        code, _, error = self.run_cli(confirm=refuse)
        self.assertEqual((code, json.loads(error)["reason_code"]), (1, "human_confirmation_required"))
        self.assert_nothing_published()
        self.github.set(auth=False)
        code, _, error = self.run_cli(confirm=self.confirm)
        self.assertEqual((code, json.loads(error)["reason_code"]), (1, "gh_not_authenticated"))
        self.assertNotIn(TOKEN, error)
        self.github.set(auth=True)
        code, output, error = self.run_cli(confirm=self.confirm)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["number"], 1)


class OptInTests(unittest.TestCase):
    """``start --create-pr`` on a real store, through all eight stages."""

    def setUp(self):
        self.base = test_workflow.WorkflowTests("test_report_dates_the_worker_summary_and_keeps_its_text")
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        root = self.base.root
        self.base.git("config", "remote.origin.url", "https://github.com/example/project.git")
        workflows = self.base.repo_root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("on: [push]\njobs: {}\n")
        (workflows / "tag.yml").write_text("on: create\njobs: {}\n")
        (workflows / "after.yml").write_text("on:\n  workflow_run:\n    workflows: [x]\njobs: {}\n")
        (workflows / "nightly.yml").write_text("on:\n  schedule:\n    - cron: '0 0 * * *'\njobs: {}\n")
        self.base.git("add", ".github")
        self.base.git("commit", "-m", "ci")
        self.repo = Repository(self.base.repo_root)
        self.base.repo = self.repo
        self.github = FakeGitHub(self, root, self.base.repo_root, "example/project")
        self.github.set(issue=json.loads(self.base.fixture.read_text()))
        pinned = test_workflow.recipe()
        # The change-risk rules also count the repository's workflow files as affected.
        pinned["checks"][1]["regression_paths"] += [".github/workflows/ci.yml", ".github/workflows/nightly.yml",
                                                 ".github/workflows/tag.yml", ".github/workflows/after.yml"]
        self.recipe = root / "recipe.json"
        self.recipe.write_text(json.dumps(pinned))
        self.base.factory = test_workflow.Factory(self.repo, self.base.agent, pinned)
        self.shown = []

    def confirm(self, action, details=None):
        self.assertEqual(self.github.read()["pulls"], [])
        self.shown.append((action, details, len(self.base.agent.calls)))

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(cli, "confirm_on_terminal", self.confirm),
            patch("factory.workflow.tempfile.gettempdir", return_value=self.base.temporary.name),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(list(args), factory_factory=lambda *_a, **_k: self.base.factory)
        reports = [json.loads(line)["create_pr"] for line in stderr.getvalue().splitlines()
                   if line.startswith('{"create_pr"')]
        return code, stdout.getvalue(), stderr.getvalue(), reports

    def start(self, *extra):
        return self.cli(
            "start", "--repo", str(self.repo.root), "--issue", "example/project#7",
            "--recipe", str(self.recipe), "--through", "report", "--allow-model-data", *extra,
        )

    def test_without_the_flag_nothing_is_published(self):
        code, _, error, reports = self.start()
        self.assertEqual((code, reports, self.shown), (0, [], []), error)
        self.assertEqual(self.github.posts(), [])

    def test_passed_run_creates_a_draft_without_asking_again(self):
        code, output, error, reports = self.start("--create-pr")
        self.assertEqual(code, 0, error)
        run_id = json.loads(output)["run_id"]
        [report] = reports
        self.assertEqual((report["number"], report["draft"], report["base"]), (1, True, "main"), report)
        self.assertIsNotNone(self.github.ref(f"refs/heads/factory/{run_id}"))
        [(_, details, model_calls)] = self.shown
        self.assertEqual(model_calls, 0)
        for expected in ("model-written code", "Repository: example/project", "Visibility: private",
                         ".github/workflows/ci.yml", ".github/workflows/tag.yml", ".github/workflows/after.yml",
                         "best effort", "Title: Update the checkout heading (#7)"):
            self.assertIn(expected, details)
        self.assertNotIn("nightly.yml", details)
        record = self.base.factory.store.run_dir(run_id) / publish.OPT_IN_FILE
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        # A later command does not publish again.
        code, _, _, reports = self.cli("stage", "report", "--repo", str(self.repo.root), "--run", run_id,
                                       "--recipe", str(self.recipe), "--allow-model-data")
        self.assertEqual((reports, len(self.github.posts())), ([], 1))

    def test_failed_creation_keeps_the_run_and_manual_create_resumes(self):
        self.github.set(fail_create=True)
        code, output, error, reports = self.start("--create-pr")
        self.assertEqual(code, 0, error)
        run_id = json.loads(output)["run_id"]
        self.assertEqual((reports[0]["created"], reports[0]["reason_code"]), (False, "pr_create_failed"))
        self.assertTrue(reports[0]["next_action"].endswith(f"--run {run_id}"), reports)
        self.assertNotIn(TOKEN, error)
        state = self.base.factory.store.load(run_id)
        self.assertEqual({record["status"] for record in state["stages"].values()}, {"passed"})
        self.github.set(fail_create=False)
        code, output, error, _ = self.cli(
            "delivery", "pr-create", "--repo", str(self.repo.root), "--run", run_id, "--title", "By hand")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["number"], 1)

    def test_last_approval_shows_the_notice_and_then_publishes(self):
        code, output, error, reports = self.cli(
            "start", "--repo", str(self.repo.root), "--issue", "example/project#7", "--recipe", str(self.recipe),
            "--through", "graph", "--allow-model-data", "--create-pr")
        self.assertEqual((code, reports), (0, []), error)
        run_id = json.loads(output)["run_id"]
        run = ("--repo", str(self.repo.root), "--run", run_id)
        self.assertEqual(self.cli("approval", "require", *run, "--stage", "report")[0], 0)
        code, _, error, reports = self.cli(
            "issue", *run, "--issue", "example/project#7", "--recipe", str(self.recipe),
            "--through", "report", "--allow-model-data")
        self.assertEqual((code, reports, self.github.posts()), (0, [], []), error)  # waits for the approval
        code, _, error, reports = self.cli("approval", "approve", *run, "--stage", "report")
        self.assertEqual(code, 0, error)
        self.assertIn("without asking again", self.shown[-1][1])
        self.assertEqual(reports[0]["number"], 1, reports)

    def test_only_the_run_commands_publish(self):
        for command in ("queue", "status", "delivery"):
            with self.subTest(command=command), patch.object(publish, "create_pr") as create:
                publish.after_command(argparse.Namespace(command=command, run=RUN_ID, repo=str(self.repo.root)))
                create.assert_not_called()

    def test_changed_origin_or_default_branch_stops_the_automatic_publish(self):
        real_time = publish.time.time
        patcher = patch.object(publish.time, "time", lambda: real_time() + publish.OPT_IN_SECONDS + 5)
        self.addCleanup(patch.stopall)
        for reason, change in (
            ("origin_changed", lambda: self.base.git(
                "config", "remote.origin.url", "git@github.com:example/project.git")),
            ("base_changed", lambda: self.github.set(
                repo={"full_name": "example/project", "default_branch": "dev", "visibility": "private"})),
            ("visibility_changed", lambda: self.github.set(
                repo={"full_name": "example/project", "default_branch": "main", "visibility": "public"})),
            ("origin_changed", lambda: self.base.git(
                "config", "remote.origin.url", "https://github.com/example/other.git")),
            ("opt_in_expired", lambda: patcher.start()),
        ):
            with self.subTest(reason=reason):
                original = publish.after_command

                def changed(args):
                    change()
                    original(args)

                self.base.git("config", "remote.origin.url", "https://github.com/example/project.git")
                self.github.set(repo={"full_name": "example/project", "default_branch": "main",
                                      "visibility": "private"})
                with patch.object(publish, "after_command", changed):
                    _, _, error, reports = self.start("--create-pr")
                self.assertEqual(reports[0]["reason_code"], reason, error)
                self.assertEqual(self.github.posts(), [])

    def test_handwritten_or_altered_choice_publishes_nothing(self):
        _, output, _, _ = self.start()
        run_id = json.loads(output)["run_id"]
        path = self.base.factory.store.run_dir(run_id) / publish.OPT_IN_FILE
        record = {
            "schema_version": 1, "run_id": run_id, "repository": "example/project", "visibility": "private",
            "origin_url": "https://github.com/example/project.git", "base": "main", "default_branch": "main",
            "revision": self.repo.revision, "title": None, "confirmed_at": int(publish.time.time()),
        }
        again = ("stage", "report", "--repo", str(self.repo.root), "--run", run_id,
                 "--recipe", str(self.recipe), "--allow-model-data")
        for extra in ({}, {"mac": "0" * 64}):
            path.write_text(json.dumps({**record, **extra}))
            _, _, error, reports = self.cli(*again)
            self.assertEqual(reports[0]["reason_code"], "opt_in_invalid", error)
        publish._save_opt_in(self.repo, self.base.factory.store, run_id, {**record, "title": "Shown (#7)"})
        _, _, error, reports = self.cli(*again)
        self.assertEqual(reports[0]["reason_code"], "title_changed", error)
        signed = json.loads(path.read_text())
        path.write_text(json.dumps({**signed, "title": None}))
        _, _, _, reports = self.cli(*again)
        self.assertEqual(reports[0]["reason_code"], "opt_in_invalid")
        self.assertEqual(self.github.posts(), [])
        path.unlink()  # revoked
        _, _, _, reports = self.cli(*again)
        self.assertEqual(reports, [])

    def test_manual_command_names_the_options_it_needs(self):
        args = argparse.Namespace(repo=".", holdout_scenario="/tmp/a b.json")
        command = publish._manual_command(args, self.repo, RUN_ID, "draft_unsupported")
        self.assertTrue(command.endswith("--title TITLE --holdout-scenario '/tmp/a b.json' --ready"), command)

    def test_issue_retitled_after_the_start_screen_is_refused(self):
        confirm = self.confirm

        def retitle(action, details=None):
            confirm(action, details)
            self.github.set(issue={**self.github.read()["issue"], "title": "Something else"})

        self.confirm = retitle
        code, _, error, reports = self.start("--create-pr")
        self.assertEqual((code, reports[0]["reason_code"]), (0, "title_changed"), error)
        self.assertEqual(self.github.posts(), [])

    def test_unavailable_key_stops_before_the_confirmation(self):
        for patcher in (
            patch.object(publish.runtime_auth, "supported", return_value=False),
            patch.object(publish, "_opt_in_mac", return_value=None),
        ):
            with patcher:
                code, _, error, _ = self.start("--create-pr")
            self.assertEqual((code, json.loads(error)["reason_code"]), (1, "signing_key_unavailable"), error)
        self.assertEqual((self.shown, self.base.agent.calls), ([], []))

    def test_repository_test_output_and_waive_reason_stay_private(self):
        sentinel = "SENTINEL-TEST-OUTPUT"
        pinned = json.loads(self.recipe.read_text())
        outcomes = []

        def repository_test(_factory, _state, _run_id, edits, **_):
            outcomes.append(not edits or len(outcomes) > 1)  # the first candidate fails
            return {"check_id": "review-heading", "passed": outcomes[-1], "exit_code": int(not outcomes[-1]),
                    "timed_out": False, "output": sentinel, "reported_tests": None}

        for designation, waived in (
            ({"check_id": "review-heading"}, False), ({"waive_reason": sentinel + " reason"}, True),
        ):
            with self.subTest(waived=waived):
                pinned["repository_test"] = designation
                self.recipe.write_text(json.dumps(pinned))
                self.base.factory = test_workflow.Factory(self.repo, self.base.agent, pinned)
                self.github.set(pulls=[], log=[])
                with patch.object(test_workflow.Factory, "_repository_test", repository_test):
                    code, output, error, reports = self.start("--create-pr")
                self.assertEqual((code, reports[0].get("number")), (0, 1), f"{reports} {error}")
                run_id = json.loads(output)["run_id"]
                if not waived:
                    self.assertIn(sentinel, self.base.factory.store.implement_test_failure(run_id, 1)["output"])
                [pull] = self.github.read()["pulls"]
                run_dir = self.base.factory.store.run_dir(run_id)
                published = (pull["title"] + pull["body"] + json.dumps(reports)
                             + (run_dir / publish.INTENT_FILE).read_text()
                             + (run_dir / publish.OPT_IN_FILE).read_text()
                             + json.dumps(self.github.read()["log"]))
                self.assertNotIn(sentinel, published)
                self.assertEqual("Repository test before review: waived" in pull["body"], waived)
                self.assertIn("- recipe/review-heading: passed", pull["body"])

    def test_start_refusals_create_no_run(self):
        for reason, prepare, extra in (
            ("opt_in_unsupported", lambda: None, ("--issue-fixture", str(self.base.fixture))),
            ("base_missing", lambda: None, ("--pr-base", "nope")),
            ("gh_not_authenticated", lambda: self.github.set(auth=False), ()),
        ):
            with self.subTest(reason=reason):
                prepare()
                code, _, error, _ = self.start("--create-pr", *extra)
                self.assertEqual((code, json.loads(error)["reason_code"]), (1, reason), error)
                self.assertEqual(self.base.agent.calls, [])

        def refuse(*_):
            raise cli.HumanConfirmationError("not confirmed")

        self.github.set(auth=True)
        self.confirm = refuse
        code, _, error, _ = self.start("--create-pr")
        self.assertEqual((code, json.loads(error)["reason_code"]), (1, "human_confirmation_required"))
        self.assertEqual(self.base.agent.calls, [])

    def test_saved_run_cannot_opt_in(self):
        _, output, _, _ = self.start()
        run_id = json.loads(output)["run_id"]
        code, _, error, reports = self.start("--create-pr", "--run", run_id)
        self.assertEqual((code, json.loads(error)["reason_code"], reports), (1, "opt_in_at_creation", []), error)
        self.assertEqual(self.github.posts(), [])


class NoticeTests(unittest.TestCase):
    """The conditions for publishing without a confirmation at that moment."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.approval = {"stage": "implement", "approved_at_ms": 1}
        self.state = {"revision": "a" * 40, "risk_approvals": {"implement": self.approval}}
        self.receipt = {
            "identity": {"candidate_sha": "b" * 40},
            "verification": {"change_risk": {"approval": "approved"}},
        }
        directory = Path(self.temporary.name)
        self.repo = type("Repo", (), {
            "state_dir": directory, "root": directory, "common_dir": directory, "main_root": directory})()
        patcher = patch.object(publish.runtime_auth, "load_key", lambda **_: b"k" * 32)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.opt_in = self.signed({
            "origin_url": "url", "repository": "o/n", "revision": "a" * 40,
            "confirmed_at": int(publish.time.time())})
        self.changed = [("M", "index.html")]
        for patcher in (
            patch.object(publish, "_origin", lambda _repo: ("url", "o/n")),
            patch.object(publish, "_changed_files", lambda *_: self.changed),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def signed(self, record):
        return {**record, "mac": publish._opt_in_mac(self.repo, record)}

    def check(self):
        publish._check_opt_in(self.repo, self.opt_in, self.state, self.receipt)

    def refused(self, reason):
        with self.assertRaises(publish.PublishError) as caught:
            self.check()
        self.assertEqual(caught.exception.reason_code, reason)

    def test_high_risk_needs_the_notice_bound_to_the_current_approval(self):
        self.refused("high_risk_needs_notice")
        directory = Path(self.temporary.name)

        class Store:
            def __init__(inner, _path):
                pass

            def run_dir(inner, _run_id):
                return directory

            def load(inner, _run_id):
                return self.state

        repo = self.repo
        with patch.object(publish, "Store", Store):
            self.assertIsNone(publish.approval_notice(repo, RUN_ID))
            record = {
                "schema_version": 1, "run_id": RUN_ID, "base": "main",
                **{name: value for name, value in self.opt_in.items() if name != "mac"}}
            # A file nobody signed gets no notice and is never signed afterwards.
            publish._write_record(Store(None), RUN_ID, publish.OPT_IN_FILE, record)
            self.assertIsNone(publish.approval_notice(repo, RUN_ID))
            publish.record_notice(repo, RUN_ID, "shown")
            self.assertNotIn("mac", publish._read_record(Store(None), RUN_ID, publish.OPT_IN_FILE))
            publish._save_opt_in(repo, Store(None), RUN_ID, record)
            notice = publish.approval_notice(repo, RUN_ID)
            self.assertIn("creates a draft pull request", notice)
            self.assertIn("model-written code", notice)
            publish.record_notice(repo, RUN_ID, notice)
            self.opt_in = publish._read_record(Store(None), RUN_ID, publish.OPT_IN_FILE)
        self.check()
        self.state["risk_approvals"]["implement"] = {**self.approval, "approved_at_ms": 2}
        self.refused("high_risk_needs_notice")

    def test_record_from_another_repository_or_the_future_is_refused(self):
        self.receipt["verification"]["change_risk"]["approval"] = "not_required"
        self.check()
        original = self.repo
        other = Path(self.temporary.name) / "other"
        other.mkdir()
        self.repo = type("Repo", (), {
            "state_dir": other, "root": other, "common_dir": other, "main_root": other})()
        self.refused("opt_in_invalid")
        self.repo = original
        self.opt_in = self.signed({**self.opt_in, "confirmed_at": int(publish.time.time()) + 3600})
        self.refused("opt_in_expired")

    def test_moved_revision_is_refused(self):
        self.receipt["verification"]["change_risk"]["approval"] = "not_required"
        self.state["revision"] = "c" * 40
        self.refused("base_changed")

    def test_ci_changes_are_left_to_a_person(self):
        self.receipt["verification"]["change_risk"]["approval"] = "not_required"
        self.check()
        self.changed = [("M", ".GitHub/workflows/ci.yml")]
        self.refused("ci_files_changed")


if __name__ == "__main__":
    unittest.main()
