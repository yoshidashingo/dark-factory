"""Following up a published pull request: a fake gh that only answers reads."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_publish
from factory import cli, pr_status, publish
from factory.state import STAGES


RUN_ID = test_publish.RUN_ID

FAKE_GH = '''
import json, sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

path = Path(__file__).with_name("status.json")
state = json.loads(path.read_text())
args = sys.argv[1:]
state["log"].append(args)

def done(value=None, code=0):
    path.write_text(json.dumps(state))
    if value is not None:
        print(json.dumps(value))
    raise SystemExit(code)

if args[:2] == ["auth", "status"]:
    done()
if args[:4] == ["api", "--hostname", "github.com", "graphql"]:
    if state["graphql_fails"]:
        done(code=1)
    cursor = next((a[len("cursor="):] for a in args if a.startswith("cursor=")), "0")
    index = int(cursor)
    threads = state["threads"]
    size = state["thread_page"]
    more = index + size < len(threads)
    done({"data": {"repository": {"pullRequest": {"reviewThreads": {
        "totalCount": len(threads),
        "pageInfo": {"hasNextPage": more, "endCursor": str(index + size)},
        "nodes": [{"isResolved": resolved, "comments": {"nodes": [{"author": {"login": login}}]}}
                  for resolved, login in threads[index:index + size]],
    }}}}})
url = urlsplit(args[-1])
query = parse_qs(url.query)

def page():
    size, number = int(query["per_page"][0]), int(query["page"][0])
    return slice((number - 1) * size, number * size)

if url.path == "repos/example/repo":
    done({"full_name": "example/repo", "default_branch": "main", "visibility": "private"})
if url.path.startswith("repos/example/repo/git/matching-refs/heads/"):
    done([{"ref": "refs/heads/main", "object": {"sha": state["tip"]}}] if state["tip"] else [])
if url.path == "repos/example/repo/pulls/1":
    done(state["pull"])
if url.path == "repos/example/repo/pulls/1/reviews":
    done(state["reviews"][page()])
if url.path.endswith("/check-runs"):
    assert query["filter"] == ["all"]
    done({"total_count": len(state["check_runs"]), "check_runs": state["check_runs"][page()]})
if url.path.endswith("/statuses"):
    done(state["statuses"][page()])
done(code=1)
'''


def check(name="tests", conclusion="success", status="completed", app="github-actions"):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"slug": app},
            "output": {"text": "CHECK OUTPUT TEXT"}}


def review(login, state, commit):
    return {"user": {"login": login}, "state": state, "commit_id": commit, "body": "REVIEW BODY TEXT"}


class PrStatusTests(unittest.TestCase):
    def setUp(self):
        fixture = test_publish.PublishTests("test_ready_base_and_title_options")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for stage in STAGES:
            self.assertIn(stage, fixture.state["stages"])
        created = fixture.create()
        self.assertEqual(created["number"], 1)
        self.fixture = fixture
        self.head = fixture.base.candidate_sha
        self.base_sha = fixture.base.base_sha
        directory = Path(fixture.github.path).parent
        (directory / "gh").write_text(f"#!{sys.executable}\n{FAKE_GH}", encoding="utf-8")
        self.path = directory / "status.json"
        self.path.write_text(json.dumps({
            "log": [], "tip": self.base_sha, "graphql_fails": False, "threads": [], "thread_page": 100,
            "check_runs": [check()], "statuses": [], "reviews": [],
            "pull": {
                "number": 1, "state": "open", "merged": False, "draft": True,
                "head": {"ref": f"factory/{RUN_ID}", "sha": self.head, "repo": {"full_name": "example/repo"}},
                "base": {"ref": "main"},
            },
        }))

    def read(self):
        return json.loads(self.path.read_text())

    def set(self, **values):
        self.path.write_text(json.dumps({**self.read(), **values}))

    def status(self, **options):
        return pr_status.status(self.fixture.repo, self.fixture.store, RUN_ID, **options)

    def assert_only_reads(self):
        log = self.read()["log"]
        self.assertTrue(log)
        for args in log:
            if args[:2] == ["auth", "status"]:
                continue
            self.assertEqual(args[:3], ["api", "--hostname", "github.com"], args)
            if args[3] == "graphql":
                [query] = [a for a in args if a.startswith("query=")]
                self.assertTrue(query.startswith("query=query("), query)
                self.assertNotIn("mutation", query)
                self.assertEqual({a for a in args if a.startswith("-")}, {"--hostname", "-f", "-F"})
            else:
                self.assertEqual(len(args), 4, args)  # a bare route is a GET

    def test_passed_checks_and_only_reads(self):
        saved = (self.fixture.base.run_dir / publish.INTENT_FILE).read_bytes()
        report = self.status()
        self.assertEqual(report["verdict"], "checks_passed")
        self.assertTrue(report["evidence"]["applies"])
        self.assertEqual((report["pull_request"]["state"], report["pull_request"]["draft"]), ("open", True))
        self.assertEqual(report["checks"]["items"][0]["issuer"], "github-actions")
        self.assertEqual(report["checks"]["required_checks"], "unknown")
        text = json.dumps(report)
        for absent in ("CHECK OUTPUT TEXT", "REVIEW BODY TEXT"):
            self.assertNotIn(absent, text)
        self.assertNotRegex(text.casefold(), r"mergeable|safe to merge")
        self.assertEqual((self.fixture.base.run_dir / publish.INTENT_FILE).read_bytes(), saved)
        self.assert_only_reads()

    def test_foreign_head_changed_base_and_moved_base(self):
        pull = self.read()["pull"]
        self.set(pull={**pull, "head": {**pull["head"], "sha": "a" * 40}})
        report = self.status()
        self.assertEqual(report["verdict"], "evidence_no_longer_applies")
        self.assertEqual(report["evidence"]["changes"], ["head_changed"])
        self.assertEqual(report["checks"]["sha"], "a" * 40)
        self.set(pull={**pull, "base": {"ref": "release"}})
        self.assertEqual(self.status()["evidence"]["changes"], ["base_changed"])
        self.set(pull=pull, tip="b" * 40)
        self.assertEqual(self.status()["evidence"]["changes"], ["base_moved"])
        # After a merge the base has moved because of the merge itself.
        self.set(pull={**pull, "state": "closed", "merged": True})
        self.assertEqual(self.status()["verdict"], "merged")
        self.set(pull={**pull, "state": "closed"}, tip=None)
        self.assertEqual(self.status()["verdict"], "closed")
        self.assert_only_reads()

    def test_earlier_failure_stays_after_a_later_pass(self):
        self.set(check_runs=[check(), check(conclusion="failure")])
        report = self.status()
        self.assertEqual(report["verdict"], "checks_failed")
        self.assertEqual([item["conclusion"] for item in report["checks"]["items"]], ["failure", "success"])
        status = {"context": "ci/x", "creator": {"login": "bot"}}
        self.set(check_runs=[], statuses=[{**status, "state": "success"}, {**status, "state": "failure"}])
        self.assertEqual(self.status()["verdict"], "checks_failed")
        self.set(statuses=[{**status, "state": "success"}, {**status, "state": "pending"}])
        self.assertEqual(self.status()["verdict"], "checks_passed")
        # Another issuer's success does not stand in for a pending one.
        self.set(statuses=[{**status, "state": "success"},
                           {**status, "creator": {"login": "other"}, "state": "pending"}])
        self.assertEqual(self.status()["verdict"], "checks_pending")

    def test_no_checks_pending_and_skipped_are_not_passed(self):
        self.set(check_runs=[])
        self.assertEqual(self.status()["verdict"], "no_checks")
        self.set(check_runs=[check(status="in_progress", conclusion=None)])
        self.assertEqual(self.status()["verdict"], "checks_pending")
        self.set(check_runs=[check(conclusion="skipped")])
        self.assertEqual(self.status()["verdict"], "no_successful_checks")

    def test_pagination_is_followed_and_incomplete_lists_are_unknown(self):
        runs = [check(f"c{n}") for n in range(70)] + [check("last", "failure")]
        reviews = [review(f"u{n}", "COMMENTED", self.head) for n in range(60)]
        reviews.append(review("late", "CHANGES_REQUESTED", self.head))
        self.set(check_runs=runs, reviews=reviews, threads=[[True, "a"]] * 3 + [[False, "z"]], thread_page=2)
        report = self.status()
        self.assertEqual(report["checks"]["counts"], {"failed": 1, "pending": 0, "passed": 70})
        self.assertEqual(report["reviews"]["changes_requested"], {"count": 1, "logins": ["late"]})
        self.assertEqual((report["threads"]["unresolved"], report["threads"]["unresolved_logins"]), (1, ["z"]))
        self.set(check_runs=[check()], reviews=reviews)
        with patch.object(pr_status, "_MAX_PAGES", 1):
            report = self.status()
        self.assertEqual(report["verdict"], "unknown")
        self.assertFalse(report["reviews"]["complete"])
        self.assertIsNone(report["reviews"]["changes_requested"])
        self.assertIsNone(report["threads"]["unresolved"])
        self.assert_only_reads()

    def test_truncated_check_list_and_failed_graphql_are_unknown(self):
        self.set(graphql_fails=True)
        report = self.status()
        self.assertEqual((report["verdict"], report["threads"]["unresolved"]), ("unknown", None))
        self.set(graphql_fails=False, check_runs=[check(f"c{n}") for n in range(40)])
        with patch.object(pr_status, "_MAX_PAGES", 1):
            self.assertEqual(self.status()["checks"]["state"], "unknown")

    def test_review_decisions_and_threads(self):
        self.set(reviews=[
            review("a", "CHANGES_REQUESTED", self.head), review("a", "COMMENTED", self.head),
            review("b", "CHANGES_REQUESTED", self.head), review("b", "APPROVED", self.head),
            review("c", "APPROVED", "c" * 40), review("d", "CHANGES_REQUESTED", self.head),
            review("d", "DISMISSED", self.head),
        ])
        report = self.status()
        self.assertEqual(report["verdict"], "changes_requested")
        self.assertEqual(report["reviews"]["changes_requested"]["logins"], ["a"])
        self.assertEqual(report["reviews"]["approved_head"]["logins"], ["b"])
        self.assertEqual(report["reviews"]["approved_older_commit"]["logins"], ["c"])
        self.set(reviews=[], threads=[[False, "a"]])
        self.assertEqual(self.status()["verdict"], "unresolved_threads")

    def test_control_characters_and_long_or_secret_names(self):
        hostile = "a\x1b[31m\r\n\x9b\u202eb" + "x" * 500
        self.set(
            check_runs=[check(hostile, app=hostile), check(test_publish.TOKEN)],
            statuses=[{"context": hostile, "creator": {"login": hostile}, "state": "success"}],
            reviews=[review(hostile, "APPROVED", self.head)], threads=[[False, hostile]],
        )
        report = self.status()
        text = json.dumps(report, ensure_ascii=False)
        for absent in ("\x1b", "\x9b", "\u202e", "\\u001b", "\\r", test_publish.TOKEN):
            self.assertNotIn(absent, text)
        self.assertIn("(redacted)", text)
        self.assertTrue(all(len(item["name"]) <= 120 for item in report["checks"]["items"]))

    def test_wait_polls_with_backoff_until_done_or_timed_out(self):
        self.set(check_runs=[check(status="queued", conclusion=None)])
        clock, slept = [0.0], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds
            if len(slept) == 3:
                self.set(check_runs=[check()])

        with patch.object(pr_status.time, "sleep", sleep), \
                patch.object(pr_status.time, "monotonic", lambda: clock[0]):
            report = self.status(wait=True)
            self.assertEqual((report["verdict"], report["wait"]), ("checks_passed", {"timed_out": False}))
            self.assertEqual(slept, [10, 20, 40])
            self.set(check_runs=[])
            slept.clear()
            clock[0] = 0.0
            with patch.object(self, "set"):
                report = self.status(wait=True, timeout=25)
        self.assertEqual((report["verdict"], report["wait"]), ("no_checks", {"timed_out": True}))
        self.assertEqual(slept, [10, 15])
        self.assert_only_reads()

    def test_refusals(self):
        for options in ({"timeout": 5}, {"wait": True, "timeout": 0}):
            with self.assertRaises(publish.PublishError) as caught:
                self.status(**options)
            self.assertEqual(caught.exception.reason_code, "timeout_invalid")
        record = self.fixture.base.run_dir / publish.INTENT_FILE
        saved = json.loads(record.read_text())
        for value, reason in (
            ({**saved, "repository": "other/repo"}, "record_repository_mismatch"),
            ({**saved, "repository": "example/.."}, "record_invalid"),
            ({k: v for k, v in saved.items() if k != "pull_request"}, "pr_record_missing"),
        ):
            record.write_text(json.dumps(value))
            with self.assertRaises(publish.PublishError) as caught:
                self.status()
            self.assertEqual(caught.exception.reason_code, reason)
        self.assertEqual(self.read()["log"], [])

    def test_cli_and_pr_create_output_name_the_command(self):
        with patch.object(cli, "Store", lambda _state: self.fixture.store):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(["delivery", "pr-status", "--repo", str(self.fixture.repo.root), "--run", RUN_ID])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["verdict"], "checks_passed")
        result = publish.with_status_command({"run_id": RUN_ID}, "a repo")
        self.assertEqual(
            result["status_command"], f"factory delivery pr-status --repo 'a repo' --run {RUN_ID}")


if __name__ == "__main__":
    unittest.main()
