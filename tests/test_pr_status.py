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
        "totalCount": len(threads) + state.get("extra_threads", 0),
        "pageInfo": {"hasNextPage": more, "endCursor": str(index + size)},
        "nodes": [{"isResolved": resolved, "comments": {"nodes": [{"author": {"login": login}}]}}
                  for resolved, login in threads[index:index + size]],
    }}}}, **({"errors": [{"message": "x"}]} if state.get("graphql_errors") else {})})
url = urlsplit(args[-1])
query = parse_qs(url.query)

def page():
    size, number = int(query["per_page"][0]), int(query["page"][0])
    return slice((number - 1) * size, number * size)

if state.get("fail") and state["fail"][0] in args[-1]:
    if state["fail"][1] > 0:
        state["fail"][1] -= 1
        done(code=1)
if url.path == "repos/example/repo":
    done({"full_name": "example/repo", "default_branch": "main", "visibility": "private"})
if url.path.startswith("repos/example/repo/git/matching-refs/heads/"):
    done([{"ref": "refs/heads/main", "object": {"sha": state["tip"]}}] if state["tip"] else [])
if url.path == "repos/example/repo/pulls":
    done([state["pull"]])
if url.path == "repos/example/repo/pulls/1":
    state["pull_reads"] = state.get("pull_reads", 0) + 1
    if state.get("pull_later") and state["pull_reads"] > 1:
        done(state["pull_later"])
    done(state["pull"])
if url.path == "repos/example/repo/pulls/1/reviews":
    done(state["reviews"][page()])
if url.path.endswith("/check-runs"):
    assert query["filter"] == ["all"]
    total = len(state["check_runs"]) + state.get("extra_total", 0)
    done({"total_count": total, "check_runs": state["check_runs"][page()]})
if url.path.endswith("/check-suites"):
    done({"total_count": len(state["suites"]), "check_suites": state["suites"][page()]})
if url.path == "repos/example/repo/actions/runs":
    done({"total_count": len(state["runs"]), "workflow_runs": state["runs"][page()]})
if "/attempts/" in url.path:
    done(state["attempts"][url.path.rsplit("/", 1)[1]])
if url.path.endswith("/statuses"):
    done(state["statuses"][page()])
done(code=1)
'''


def check(name="tests", conclusion="success", status="completed", app="github-actions"):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"slug": app},
            "output": {"text": "CHECK OUTPUT TEXT"}}


def review(login, state, commit, user_id=None):
    identifier = user_id if user_id is not None else int.from_bytes(login.encode(), "big")
    return {"user": {"login": login, "id": identifier}, "state": state, "commit_id": commit,
            "body": "REVIEW BODY TEXT"}


def suite(app, status="completed", conclusion="success", count=1):
    return {"app": {"slug": app}, "status": status, "conclusion": conclusion, "latest_check_runs_count": count}


def workflow(status="completed", conclusion="success", attempt=1, name="CI"):
    return {"id": 5, "name": name, "status": status, "conclusion": conclusion, "run_attempt": attempt}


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
            "check_runs": [check()], "statuses": [], "reviews": [], "suites": [], "runs": [], "attempts": {},
            "pull": {
                "number": 1, "html_url": "https://github.com/example/repo/pull/1", "state": "open", "merged": False, "draft": True,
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
            review("c", "APPROVED", "c" * 40), review("d", "DISMISSED", self.head),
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

    @contextlib.contextmanager
    def clock(self, on_sleep=lambda count: None):
        now, slept = [0.0], []

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds
            on_sleep(len(slept))

        with patch.object(pr_status, "_sleep", sleep), patch.object(pr_status, "_clock", lambda: now[0]):
            yield now, slept

    def test_wait_polls_with_backoff_until_done_or_timed_out(self):
        self.set(check_runs=[check(status="queued", conclusion=None)])
        with self.clock(lambda count: count == 3 and self.set(check_runs=[check()])) as (_, slept):
            report = self.status(wait=True)
        self.assertEqual((report["verdict"], report["wait"]), ("checks_passed", {"timed_out": False}))
        self.assertEqual(slept, [10, 20, 40])
        self.set(check_runs=[])
        with self.clock() as (_, slept):
            report = self.status(wait=True, timeout=25)
        self.assertEqual((report["verdict"], report["wait"]), ("no_checks", {"timed_out": True}))
        self.assertEqual(slept, [10, 15])
        self.assert_only_reads()

    def test_wait_stops_for_a_closed_pull_request_or_lost_evidence(self):
        pull = self.read()["pull"]
        pending = [check(status="queued", conclusion=None)]
        for change in (
            {"pull": {**pull, "state": "closed"}, "check_runs": []},
            {"pull": {**pull, "state": "closed", "merged": True}, "check_runs": pending},
            {"pull": pull, "check_runs": pending, "tip": "b" * 40},
        ):
            self.set(**change)
            with self.clock() as (_, slept):
                report = self.status(wait=True)
            self.assertEqual((slept, report["wait"]), ([], {"timed_out": False}), change)

    def test_wait_tolerates_a_few_failed_requests(self):
        pending = [check(status="queued", conclusion=None)]
        self.set(check_runs=pending)

        def recover(count):
            if count == 1:
                self.set(fail=["/statuses", 2])
            if count == 3:
                self.set(check_runs=[check()])

        with self.clock(recover):
            self.assertEqual(self.status(wait=True)["verdict"], "checks_passed")
        self.set(check_runs=pending)
        with self.clock(lambda count: count == 1 and self.set(fail=["/statuses", 99])) as (_, slept):
            report = self.status(wait=True)
        self.assertEqual(report["verdict"], "checks_pending")
        self.assertEqual(report["wait"], {"timed_out": False, "error": "github_request_failed"})
        self.assertEqual(len(slept), 4)
        with self.clock(), self.assertRaises(publish.PublishError):
            self.status(wait=True)  # no report at all: the error stays an error

    def test_wait_retries_the_lists_it_can_do_without(self):
        for route in ("/check-suites", "/actions/runs", "/attempts/"):
            self.set(runs=[workflow(attempt=2)], attempts={"1": workflow()}, fail=[route, 3])
            with self.clock() as (_, slept):
                report = self.status(wait=True)
            self.assertEqual((report["verdict"], len(slept)), ("checks_passed", 3), route)
            self.set(fail=[route, 99])
            with self.clock() as (_, slept):
                report = self.status(wait=True)
            self.assertEqual((report["verdict"], len(slept)), ("unknown", 3), route)
            self.assertEqual(report["wait"], {"timed_out": False, "error": "github_request_failed"})
        self.assert_only_reads()

    def test_wait_counts_only_failures_in_a_row(self):
        pending = [check(status="queued", conclusion=None)]
        for route in ("/statuses", "/check-suites"):
            self.set(check_runs=pending, fail=[route, 2])

            def again(count):
                if count == 3:
                    self.set(fail=[route, 2])
                if count == 5:
                    self.set(check_runs=[check()])

            with self.clock(again):
                report = self.status(wait=True)
            self.assertEqual((report["verdict"], report["wait"]), ("checks_passed", {"timed_out": False}), route)

    def test_wait_does_not_retry_another_refusal(self):
        self.set(check_runs=[check(status="queued", conclusion=None)])
        real, broken = publish._api, []

        def api(repo, route):
            if broken:
                raise publish.PublishError("gh_unavailable")
            return real(repo, route)

        with self.clock(lambda count: broken.append(count)) as (_, slept), patch.object(publish, "_api", api):
            report = self.status(wait=True)
        self.assertEqual((report["wait"]["error"], len(slept)), ("gh_unavailable", 1))

    def test_unresolved_threads_rank_before_silent_apps(self):
        self.set(suites=[suite("silent-app", "queued", None, 0)], threads=[[False, "a"]])
        self.assertEqual(self.status()["verdict"], "unresolved_threads")

    def test_wait_keeps_the_deadline_between_requests(self):
        self.set(check_runs=[check(status="queued", conclusion=None)])
        with self.clock() as (now, _):
            real = publish._api

            def slow(repo, route):
                if now[0] and "/statuses" in route:
                    now[0] += 1000
                return real(repo, route)

            with patch.object(publish, "_api", slow):
                report = self.status(wait=True, timeout=100)
        self.assertEqual(report["wait"], {"timed_out": True})
        self.assertEqual(sum("/reviews" in args[-1] for args in self.read()["log"]), 1)

    def test_refusals(self):
        for options in ({"timeout": 5}, {"wait": True, "timeout": 0}, {"wait": True, "timeout": 21_601}):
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

    def test_failed_and_unfinished_suites_and_workflow_runs(self):
        self.set(suites=[suite("github-actions", conclusion="startup_failure", count=0)])
        self.assertEqual(self.status()["verdict"], "checks_failed")
        self.set(suites=[suite("ci-app", "in_progress", None, 2)])
        self.assertEqual(self.status()["verdict"], "checks_pending")
        self.set(suites=[suite("github-actions", "queued", None, 0)])
        self.assertEqual(self.status()["verdict"], "checks_pending")
        # A job behind needs: has no check run, but its workflow run is unfinished.
        self.set(suites=[], runs=[workflow("in_progress", None)])
        self.assertEqual(self.status()["verdict"], "checks_pending")
        self.set(runs=[workflow(conclusion="startup_failure")])
        self.assertEqual(self.status()["verdict"], "checks_failed")
        self.set(runs=[workflow(attempt=2)], attempts={"1": workflow(conclusion="failure")})
        self.assertEqual(self.status()["verdict"], "checks_failed")
        self.set(runs=[workflow(attempt=2)], attempts={"1": workflow()})
        self.assertEqual(self.status()["verdict"], "checks_passed")
        self.set(runs=[workflow(attempt=12)], attempts={str(n): workflow() for n in range(1, 12)}, log=[])
        self.assertEqual(self.status()["verdict"], "unknown")
        self.assertFalse(any("/attempts/" in args[-1] for args in self.read()["log"]))
        self.set(runs=[workflow(attempt=2)], attempts={"1": workflow()})
        for route in ("/check-suites", "/actions/runs", "/attempts/"):
            self.set(fail=[route, 1])
            self.assertEqual(self.status()["verdict"], "unknown", route)
        self.assert_only_reads()

    def test_silent_third_party_suite_is_neither_waited_for_nor_passed(self):
        self.set(suites=[suite("silent-app", "queued", None, 0)])
        with self.clock() as (_, slept):
            report = self.status(wait=True)
        self.assertEqual((report["verdict"], slept), ("apps_without_checks", []))
        self.assertEqual(report["checks"]["apps_without_checks"], ["silent-app"])

    def test_only_a_silent_suite_is_not_no_checks_and_is_waited_for_briefly(self):
        silent = [suite("silent-app", "queued", None, 0)]
        self.set(check_runs=[], suites=silent)
        report = self.status()
        self.assertEqual((report["verdict"], report["checks"]["state"]), ("apps_without_checks", "apps_silent"))
        with self.clock() as (_, slept):
            report = self.status(wait=True)
        self.assertEqual((report["verdict"], report["wait"]), ("apps_without_checks", {"timed_out": False}))
        self.assertEqual(slept, [10, 20, 40, 60, 60])
        with self.clock() as (_, slept):
            report = self.status(wait=True, timeout=25)
        self.assertEqual((report["wait"], slept), ({"timed_out": True}, [10, 15]))
        # Checks that show up within the grace time are seen.
        with self.clock(lambda count: count == 2 and self.set(check_runs=[check()])) as (_, slept):
            report = self.status(wait=True)
        self.assertEqual((report["checks"]["state"], slept), ("apps_silent", [10, 20]))
        self.assertEqual(report["checks"]["counts"]["passed"], 1)
        # A failure and an incomplete read still come first.
        self.set(check_runs=[], suites=silent + [suite("ci-app", conclusion="failure", count=0)])
        self.assertEqual(self.status()["verdict"], "checks_failed")
        self.set(suites=silent + [suite("ci-app", "queued", None, 1)])
        self.assertEqual(self.status()["verdict"], "checks_pending")
        self.set(suites=silent, extra_total=1)
        self.assertEqual(self.status()["verdict"], "unknown")

    def test_change_during_the_read_is_reported(self):
        pull = self.read()["pull"]
        self.set(pull_later={**pull, "head": {**pull["head"], "sha": "a" * 40}}, pull_reads=0)
        report = self.status()
        self.assertEqual(report["verdict"], "evidence_no_longer_applies")
        self.assertIn("head_changed_during_read", report["evidence"]["changes"])
        self.set(pull_later={**pull, "draft": False}, pull_reads=0)
        report = self.status()
        self.assertEqual((report["verdict"], report["evidence"]["changed_during_read"]), ("unknown", True))

    def test_reviewers_are_not_confused_and_dismissal_keeps_other_requests(self):
        ghost = review("ghost", "CHANGES_REQUESTED", self.head, 10137)
        self.set(reviews=[
            ghost, review("ghost", "APPROVED", self.head, 10137),
            {"user": None, "state": "CHANGES_REQUESTED"}, {"user": None, "state": "APPROVED"},
            review("same", "CHANGES_REQUESTED", self.head, 1), review("same", "APPROVED", self.head, 2),
            review("d", "CHANGES_REQUESTED", self.head), review("d", "DISMISSED", self.head),
        ])
        report = self.status()["reviews"]
        self.assertEqual(report["changes_requested"], {"count": 4, "logins": ["(unknown)", "d", "ghost", "same"]})
        self.set(reviews=[review("e", "APPROVED", self.head), review("e", "DISMISSED", self.head)])
        self.assertEqual(self.status()["reviews"]["approved_head"]["count"], 0)

    def test_pull_request_that_is_not_the_recorded_one(self):
        pull = self.read()["pull"]
        for head in ({**pull["head"], "ref": "other"}, {**pull["head"], "repo": {"full_name": "other/repo"}},
                     {**pull["head"], "repo": None}):
            self.set(pull={**pull, "head": head})
            self.assertEqual(self.status()["evidence"]["changes"], ["head_branch_changed"])
        self.set(pull=pull, tip=None)
        self.assertEqual(self.status()["evidence"]["changes"], ["base_missing"])
        for value in ({**pull, "number": 2}, {**pull, "head": {**pull["head"], "sha": "x/../y"}}):
            self.set(pull=value, tip=self.base_sha)
            with self.assertRaises(publish.PublishError) as caught:
                self.status()
            self.assertEqual(caught.exception.reason_code, "github_request_failed")
            self.assertFalse(any("x/../y" in args[-1] for args in self.read()["log"]))

    def test_incomplete_lists_are_never_success(self):
        for values in ({"graphql_errors": True}, {"extra_threads": 1}, {"extra_total": 1}):
            self.set(**values)
            self.assertEqual(self.status()["verdict"], "unknown", values)
            self.set(**{key: 0 for key in values})
        self.assertEqual(self.status()["verdict"], "checks_passed")
        with patch.object(pr_status, "_MAX_PAGES", 1):
            self.set(reviews=[review(f"u{n}", "COMMENTED", self.head) for n in range(15)])
            report = self.status()
            self.assertEqual((report["verdict"], report["threads"]["complete"]), ("unknown", True))
            status = {"context": "c", "creator": {"login": "bot"}, "state": "success"}
            self.set(reviews=[], statuses=[status] * 101)
            self.assertEqual(self.status()["verdict"], "unknown")
        self.set(statuses=[], threads=[[True, "x" * 30_000]])
        with patch.object(publish, "_MAX_RESPONSE_BYTES", 20_000):
            self.assertEqual(self.status()["verdict"], "unknown")

    def test_output_is_bounded_and_cleaned(self):
        pull = self.read()["pull"]
        self.set(
            pull={**pull, "base": {"ref": "a\x1bb"}},
            check_runs=[check(f"c{n}", "bad\x1b") for n in range(205)],
            threads=[[False, f"u{n:02}"] for n in range(60)],
            reviews=[review(f"r{n:02}", "COMMENTED", self.head) for n in range(60)],
        )
        report = self.status()
        self.assertEqual(report["evidence"]["base"], "ab")
        self.assertEqual({item["conclusion"] for item in report["checks"]["items"]}, {"bad"})
        self.assertEqual((len(report["checks"]["items"]), report["checks"]["omitted"]), (200, 5))
        self.assertEqual(len(report["threads"]["unresolved_logins"]), 50)
        self.assertEqual((report["reviews"]["commented"]["count"], len(report["reviews"]["commented"]["logins"])),
                         (60, 50))

    def test_invalid_records_and_completing_an_old_one(self):
        record = self.fixture.base.run_dir / publish.INTENT_FILE
        saved = json.loads(record.read_text())
        for value, reason in (
            ({**saved, "base": "a..b"}, "base_invalid"),
            ({**saved, "candidate_sha": "abc"}, "record_invalid"),
            ({**saved, "base_revision": "abc"}, "record_invalid"),
            ({**saved, "pull_request": "1"}, "record_invalid"),
            ({**saved, "pull_request": True}, "record_invalid"),
            ({**saved, "pull_request": 0}, "record_invalid"),
            ({k: v for k, v in saved.items() if k != "base_revision"}, "pr_record_outdated"),
            ({k: v for k, v in saved.items() if k not in ("base", "base_revision")}, "pr_record_outdated"),
        ):
            record.write_text(json.dumps(value))
            with self.assertRaises(publish.PublishError) as caught:
                self.status()
            self.assertEqual(caught.exception.reason_code, reason, value)
        self.assertIn("pr-create", str(caught.exception))
        self.assertTrue(self.fixture.create()["existing"])
        self.assertEqual(self.status()["verdict"], "checks_passed")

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
