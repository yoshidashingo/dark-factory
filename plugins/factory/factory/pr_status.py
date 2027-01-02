"""Read back the pull request that Factory created for a run. Nothing is written.

``delivery pr-status`` sends only GET requests and one fixed GraphQL query through
the operator's ``gh``, with the hardening of :mod:`factory.publish`. It changes
neither GitHub nor the run. Names and logins from GitHub are untrusted text, and
no comment or review body is ever kept or printed.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from . import delivery, publish, sources
from .publish import PublishError
from .state import Store


DEFAULT_TIMEOUT = 1_800
MAX_TIMEOUT = 21_600
_FIRST_DELAY = 10
_MAX_DELAY = 60
_MAX_PAGES = 100
# Check runs and reviews carry free text of up to 65,535 characters each, so their pages are small.
_RUN_PAGE = 10
_REVIEW_PAGE = 10
_MAX_ATTEMPTS = 10
_MAX_TRANSIENT = 3
# How long --wait goes on while the only thing listed is a suite with nothing in it.
_SILENT_GRACE = 180
_MAX_LISTED = 200
_MAX_LOGINS = 50
_MAX_NAME = 120
_PASSING = ("success", "neutral", "skipped")
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/(?!\.\.?$)[A-Za-z0-9_.-]{1,100}\Z")
# A query, never a mutation: review thread resolution is not in the REST API.
_THREADS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$cursor:String){"
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
    "reviewThreads(first:100,after:$cursor){totalCount pageInfo{hasNextPage endCursor} "
    "nodes{isResolved comments(first:1){nodes{author{login}}}}}}}}"
)
# Module names of their own, so that tests do not replace the clock of the whole process.
_sleep = time.sleep
_clock = time.monotonic


class _Expired(Exception):
    """The deadline of --wait passed between two requests."""


def _no_limit() -> None:
    return None


NOTE = (
    "Read-only report of what GitHub listed at this moment. Required checks and branch "
    "protection are not read. It is not a decision to merge."
)


def _clean(value: Any) -> str | None:
    """Make untrusted GitHub text safe to print: no control or format characters, bounded."""
    if not isinstance(value, str):
        return None
    text = "".join(c for c in value[: _MAX_NAME * 8] if c.isprintable())
    if sources._contains_obvious_secret(text):
        return "(redacted)"
    return text[:_MAX_NAME]


def _login(value: Any) -> str:
    return (_clean(value.get("login")) if isinstance(value, dict) else None) or "(unknown)"


def _people(logins: list[str]) -> dict[str, Any]:
    """One entry of ``logins`` per reviewer; the count is of reviewers, not of distinct names."""
    return {"count": len(logins), "logins": sorted(set(logins))[:_MAX_LOGINS]}


def _record(repo: sources.Repository, store: Store, run_id: str) -> dict[str, Any]:
    store.load(run_id)
    record = publish._read_record(store, run_id, publish.INTENT_FILE)
    if record is None or "pull_request" not in record:
        raise PublishError("pr_record_missing")
    name, number, commit = record.get("repository"), record.get("pull_request"), record.get("candidate_sha")
    base, revision = record.get("base"), record.get("base_revision")
    if base is None or revision is None:
        raise PublishError("pr_record_outdated")
    if (
        not isinstance(name, str) or not _REPOSITORY_RE.fullmatch(name)
        or type(number) is not int or number < 1
        or not isinstance(commit, str) or not delivery._OID_RE.fullmatch(commit)
        or not isinstance(base, str)
        or not isinstance(revision, str) or not delivery._OID_RE.fullmatch(revision)
    ):
        raise PublishError("record_invalid")
    publish._branch_name(repo, base)
    if publish._origin(repo)[1].casefold() != name.casefold():
        raise PublishError("record_repository_mismatch")
    return record


def _pages(
    repo: sources.Repository, route: str, size: int, key: str | None = None, check: Callable[[], None] = _no_limit
) -> tuple[list[Any], bool]:
    """Return the rows of a paged list and whether all of them were read."""
    rows: list[Any] = []
    for page in range(1, _MAX_PAGES + 1):
        check()
        value = publish._api(repo, f"{route}{'&' if '?' in route else '?'}per_page={size}&page={page}")
        total = None
        if key is not None:
            if not isinstance(value, dict) or type(value.get("total_count")) is not int:
                raise PublishError("github_request_failed")
            total, value = value["total_count"], value.get(key)
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise PublishError("github_request_failed")
        rows += value
        if total is not None and len(rows) >= total:
            return rows, True
        if len(value) < size:
            # A short page ends the list; with a total, rows are then missing.
            return rows, total is None
    return rows, False


def _optional_pages(
    repo: sources.Repository, route: str, size: int, key: str, check: Callable[[], None], failed: list[str]
) -> tuple[list[Any], bool]:
    """Like ``_pages``, but a list that cannot be read at all is incomplete, not an error."""
    try:
        return _pages(repo, route, size, key, check)
    except PublishError as exc:
        failed.append(exc.reason_code)
        return [], False


def _app(value: dict[str, Any]) -> str | None:
    app = value.get("app")
    return _clean(app.get("slug")) if isinstance(app, dict) else None


def _item(kind: str, name: Any, issuer: str | None, status: Any, conclusion: Any) -> dict[str, Any]:
    done = status == "completed"
    conclusion = (_clean(conclusion) or "unknown") if done else None
    return {
        "kind": kind, "name": _clean(name), "issuer": issuer, "conclusion": conclusion,
        "result": "pending" if not done else "passed" if conclusion in _PASSING else "failed",
    }


def _workflow_runs(
    repo: sources.Repository, name: str, sha: str, check: Callable[[], None], failed: list[str]
) -> tuple[list[dict[str, Any]], bool]:
    """GitHub Actions runs of the commit. A job behind ``needs:`` has no check run yet, but its run is unfinished."""
    runs, complete = _optional_pages(
        repo, f"repos/{name}/actions/runs?head_sha={sha}", 20, "workflow_runs", check, failed)
    items = []
    for run in runs:
        items.append(_item("workflow_run", run.get("name"), "github-actions", run.get("status"), run.get("conclusion")))
        identifier, attempt = run.get("id"), run.get("run_attempt")
        if type(identifier) is not int or type(attempt) is not int or attempt - 1 > _MAX_ATTEMPTS:
            complete = False
            continue
        # The list shows the latest attempt only; an earlier failure must stay visible.
        for number in range(1, attempt):
            check()
            try:
                earlier = publish._api(repo, f"repos/{name}/actions/runs/{identifier}/attempts/{number}")
                row = _item("workflow_run", earlier["name"], "github-actions",
                            earlier["status"], earlier["conclusion"])
            except (PublishError, KeyError, TypeError) as exc:
                if isinstance(exc, PublishError):
                    failed.append(exc.reason_code)
                complete = False
                continue
            if row["result"] == "failed":
                items.append(row)
    return items, complete


def _suites(
    repo: sources.Repository, name: str, sha: str, check: Callable[[], None], failed: list[str]
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Suites that failed or have not finished, and the apps whose suite holds nothing.

    GitHub opens a suite for every app that may write checks; one that never
    reports stays queued for good. It is neither waited for nor counted as passed.
    """
    suites, complete = _optional_pages(
        repo, f"repos/{name}/commits/{sha}/check-suites", 30, "check_suites", check, failed)
    items, silent = [], []
    for suite in suites:
        issuer = _app(suite)
        row = _item("check_suite", issuer, issuer, suite.get("status"), suite.get("conclusion"))
        if row["result"] == "pending" and suite.get("latest_check_runs_count") == 0 and issuer != "github-actions":
            silent.append(issuer or "(unknown)")
        elif row["result"] != "passed":
            items.append(row)
    return items, silent, complete


def _checks(repo: sources.Repository, name: str, sha: str, check: Callable[[], None]) -> dict[str, Any]:
    # filter=all keeps the earlier runs that a later run of the same check would hide.
    runs, runs_complete = _pages(
        repo, f"repos/{name}/commits/{sha}/check-runs?filter=all", _RUN_PAGE, "check_runs", check)
    statuses, statuses_complete = _pages(repo, f"repos/{name}/commits/{sha}/statuses", 100, None, check)
    failed: list[str] = []  # reads that did not answer; --wait tries them again
    suites, silent, suites_complete = _suites(repo, name, sha, check, failed)
    workflows, workflows_complete = _workflow_runs(repo, name, sha, check, failed)
    items = [
        _item("check_run", run.get("name"), _app(run), run.get("status"), run.get("conclusion")) for run in runs
    ]
    seen: set[tuple[str, str]] = set()
    for status in statuses:  # newest first
        context = status.get("context")
        context = context if isinstance(context, str) else ""
        creator = _login(status.get("creator"))
        latest = (context, creator) not in seen
        seen.add((context, creator))
        state = _clean(status.get("state")) or "unknown"
        if state == "pending" and not latest:
            continue  # replaced by a later status of the same issuer
        items.append({
            "kind": "status", "name": _clean(context), "issuer": creator, "conclusion": state,
            "result": "pending" if state == "pending" else "passed" if state == "success" else "failed",
        })
    items += suites + workflows
    counts = {result: sum(item["result"] == result for item in items) for result in ("failed", "pending", "passed")}
    complete = runs_complete and statuses_complete and suites_complete and workflows_complete
    # A failure stays a failure: a later pass of the same commit does not remove it.
    if counts["failed"]:
        state = "failed"
    elif counts["pending"]:
        state = "pending"
    elif not complete:
        state = "unknown"
    elif silent:
        state = "apps_silent"  # also when nothing else is listed
    elif not items:
        state = "none"
    elif any(item["conclusion"] == "success" for item in items):
        state = "passed"
    else:
        state = "no_success"  # everything was skipped or neutral
    order = {"failed": 0, "pending": 1, "passed": 2}
    items.sort(key=lambda item: order[item["result"]])
    return {
        "sha": sha, "state": state, "complete": complete, "read_failed": bool(failed), "counts": counts,
        "items": items[:_MAX_LISTED], "omitted": max(0, len(items) - _MAX_LISTED),
        "apps_without_checks": sorted(set(silent))[:_MAX_LOGINS], "required_checks": "unknown",
    }


def _reviews(
    repo: sources.Repository, name: str, number: int, head: str, check: Callable[[], None]
) -> dict[str, Any]:
    rows, complete = _pages(repo, f"repos/{name}/pulls/{number}/reviews", _REVIEW_PAGE, None, check)
    decisions: dict[tuple[str, int], tuple[str, str, bool]] = {}
    commented: dict[tuple[str, int], str] = {}
    for index, row in enumerate(rows):  # oldest first
        user = row.get("user")
        login, state = _login(user), row.get("state")
        identifier = user.get("id") if isinstance(user, dict) else None
        # A deleted or unreadable account shares its name with others, so it never replaces anyone.
        key = ("user", identifier) if type(identifier) is int and login not in ("ghost", "(unknown)") \
            else ("row", index)
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            decisions[key] = (state, login, row.get("commit_id") == head)
        elif state == "DISMISSED":
            # The dismissed review itself has this state. It does not withdraw another request for changes.
            if decisions.get(key, ("",))[0] == "APPROVED":
                del decisions[key]
        elif state == "COMMENTED":
            commented[key] = login
    changes = [login for state, login, _ in decisions.values() if state == "CHANGES_REQUESTED"]
    approved = [login for state, login, current in decisions.values() if state == "APPROVED" and current]
    older = [login for state, login, current in decisions.values() if state == "APPROVED" and not current]
    # A later page can withdraw any of these, so an incomplete list names nobody.
    known = _people if complete else lambda _logins: None
    return {
        "complete": complete, "changes_requested": known(changes), "approved_head": known(approved),
        "approved_older_commit": known(older), "commented": known(list(commented.values())),
    }


def _threads(repo: sources.Repository, name: str, number: int, check: Callable[[], None]) -> dict[str, Any]:
    """Unresolved review threads. Anything not read completely is unknown, never none."""
    owner, repository = name.split("/", 1)
    unresolved, logins, read, cursor = 0, set(), 0, None
    complete = False
    for _ in range(_MAX_PAGES):
        args = ["api", "--hostname", "github.com", "graphql", "-f", f"query={_THREADS_QUERY}",
                "-f", f"owner={owner}", "-f", f"name={repository}", "-F", f"number={number}"]
        if cursor is not None:
            args += ["-f", f"cursor={cursor}"]
        check()
        try:
            code, output = publish._run_gh(repo, *args)
            if code != 0 or len(output) > publish._MAX_RESPONSE_BYTES:
                break
            value = json.loads(output.decode("utf-8", "strict"))
            if value.get("errors"):
                break
            threads = value["data"]["repository"]["pullRequest"]["reviewThreads"]
            nodes, page = threads["nodes"], threads["pageInfo"]
            for node in nodes:
                read += 1
                if node["isResolved"] is not True:
                    unresolved += 1
                    first = node["comments"]["nodes"]
                    logins.add(_login(first[0]["author"]) if first else "(unknown)")
            if page["hasNextPage"] is False:
                complete = read == threads["totalCount"]
                break
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor:
                break
        except (PublishError, UnicodeError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
            break
    return {
        "complete": complete,
        "unresolved": unresolved if complete else None,
        "unresolved_at_least": unresolved,
        "unresolved_logins": sorted(logins)[:_MAX_LOGINS],
    }


def _snapshot(repo: sources.Repository, record: dict[str, Any], name: str) -> dict[str, Any]:
    """The pull request and the base tip as GitHub reports them now."""
    number = record["pull_request"]
    pull = publish._api(repo, f"repos/{name}/pulls/{number}")
    try:
        if pull["number"] != number or pull["state"] not in ("open", "closed"):
            raise PublishError("github_request_failed")
        head, live_base = pull["head"]["sha"], pull["base"]["ref"]
        head_repo = pull["head"]["repo"]
        value = {
            "head": head, "head_ref": pull["head"]["ref"],
            "head_repository": str(head_repo["full_name"]) if head_repo else "",
            "base": live_base, "state": "merged" if pull["merged"] is True else pull["state"],
            "draft": bool(pull["draft"]),
        }
        if not delivery._OID_RE.fullmatch(head) or not isinstance(live_base, str):
            raise PublishError("github_request_failed")
    except (KeyError, TypeError) as exc:
        raise PublishError("github_request_failed") from exc
    return {**value, "tip": publish._remote_tip(repo, name, record["base"])}


def _changes(record: dict[str, Any], name: str, live: dict[str, Any]) -> list[str]:
    changes = []
    if live["head"] != record["candidate_sha"]:
        changes.append("head_changed")
    if live["head_ref"] != f"factory/{record['run_id']}" or live["head_repository"].casefold() != name.casefold():
        changes.append("head_branch_changed")
    if live["base"] != record["base"]:
        changes.append("base_changed")
    # After a merge or a close the base moves on its own, so only an open pull request counts it.
    if live["state"] == "open":
        if live["tip"] is None:
            changes.append("base_missing")
        elif live["tip"] != record["base_revision"]:
            changes.append("base_moved")
    return changes


def _report(
    repo: sources.Repository, record: dict[str, Any], name: str, check: Callable[[], None]
) -> dict[str, Any]:
    number = record["pull_request"]
    check()
    before = _snapshot(repo, record, name)
    checks = _checks(repo, name, before["head"], check)
    reviews = _reviews(repo, name, number, before["head"], check)
    threads = _threads(repo, name, number, check)
    # Read again: what was true before the lists were read may not be true now.
    check()
    live = _snapshot(repo, record, name)
    changes = _changes(record, name, live)
    if live["head"] != before["head"]:
        changes.append("head_changed_during_read")  # the checks below belong to the earlier head
    moved_during_read = live != before
    state, requested = live["state"], reviews["changes_requested"]
    # The first that applies. None of these says that the change may be merged.
    verdict = next(value for value, applies in (
        ("evidence_no_longer_applies", bool(changes)),
        ("merged", state == "merged"),
        ("closed", state == "closed"),
        ("checks_failed", checks["state"] == "failed"),
        ("changes_requested", bool(requested and requested["count"])),
        ("checks_pending", checks["state"] == "pending"),
        ("unknown", moved_during_read or checks["state"] == "unknown"
         or not reviews["complete"] or not threads["complete"]),
        ("no_checks", checks["state"] == "none"),
        ("unresolved_threads", bool(threads["unresolved"])),
        ("apps_without_checks", checks["state"] == "apps_silent"),
        ("no_successful_checks", checks["state"] == "no_success"),
        ("checks_passed", True),
    ) if applies)
    tip = live["tip"]
    return {
        "run_id": record["run_id"], "repository": name, "verdict": verdict, "note": NOTE,
        "pull_request": {
            "number": number, "url": f"https://github.com/{name}/pull/{number}",
            "state": state, "draft": live["draft"],
        },
        "evidence": {
            "applies": not changes, "changes": changes, "changed_during_read": moved_during_read,
            "recorded_head": record["candidate_sha"], "head": live["head"],
            "recorded_base": record["base"], "base": _clean(live["base"]),
            "recorded_base_revision": record["base_revision"], "base_tip": tip,
            "base_moved": None if tip is None else tip != record["base_revision"],
        },
        "checks": checks, "reviews": reviews, "threads": threads,
    }


def status(
    repo: sources.Repository, store: Store, run_id: str, *, wait: bool = False, timeout: int | None = None
) -> dict[str, Any]:
    """Report the pull request of a run. With ``wait``, poll until no check is pending."""
    if timeout is not None and (not wait or not 1 <= timeout <= MAX_TIMEOUT):
        raise PublishError("timeout_invalid")
    record = _record(repo, store, run_id)
    name = publish._github_repository(repo, record["repository"])["full_name"]
    if not wait:
        return _report(repo, record, name, _no_limit)
    started = _clock()
    deadline = started + (DEFAULT_TIMEOUT if timeout is None else timeout)

    def in_time() -> None:
        if _clock() >= deadline:
            raise _Expired

    delay, failures, last = _FIRST_DELAY, 0, None
    while True:
        try:
            # The first report is always completed, so that there is one to print.
            report = _report(repo, record, name, _no_limit if last is None else in_time)
        except _Expired:
            return {**last, "wait": {"timed_out": True}}
        except PublishError as exc:
            failures += 1
            if exc.reason_code != "github_request_failed" or failures > _MAX_TRANSIENT:
                if last is None:
                    raise
                return {**last, "wait": {"timed_out": False, "error": exc.reason_code}}
        else:
            last, checks = report, report["checks"]
            failures = failures + 1 if checks["read_failed"] else 0
            # Just after a push no check may be registered yet, so "none" is waited for too.
            live = report["pull_request"]["state"] == "open" and report["evidence"]["applies"]
            # Right after a push the only listing may be the suite of an app that never reports,
            # while real checks are still on their way.
            only_silent = checks["state"] == "apps_silent" and not checks["items"]
            unfinished = live and (
                checks["read_failed"] or checks["counts"]["pending"] > 0 or checks["state"] == "none"
                or (only_silent and _clock() - started < _SILENT_GRACE)
            )
            if live and failures > _MAX_TRANSIENT:
                return {**report, "wait": {"timed_out": False, "error": "github_request_failed"}}
            if not unfinished:
                return {**report, "wait": {"timed_out": False}}
        remaining = deadline - _clock()
        if remaining <= 0:
            if last is None:
                raise PublishError("github_request_failed")
            return {**last, "wait": {"timed_out": True}}
        _sleep(min(delay, remaining))
        delay = min(delay * 2, _MAX_DELAY)
