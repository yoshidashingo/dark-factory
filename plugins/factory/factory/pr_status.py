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
from typing import Any

from . import delivery, publish, sources
from .publish import PublishError
from .state import Store


DEFAULT_TIMEOUT = 1_800
MAX_TIMEOUT = 21_600
_FIRST_DELAY = 10
_MAX_DELAY = 60
_MAX_PAGES = 34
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


def _people(logins: set[str]) -> dict[str, Any]:
    return {"count": len(logins), "logins": sorted(logins)[:_MAX_LOGINS]}


def _record(repo: sources.Repository, store: Store, run_id: str) -> dict[str, Any]:
    store.load(run_id)
    record = publish._read_record(store, run_id, publish.INTENT_FILE)
    if record is None or "pull_request" not in record:
        raise PublishError("pr_record_missing")
    name, number, commit = record.get("repository"), record.get("pull_request"), record.get("candidate_sha")
    base = record.get("base")
    if (
        not isinstance(name, str) or not _REPOSITORY_RE.fullmatch(name)
        or type(number) is not int or number < 1
        or not isinstance(commit, str) or not delivery._OID_RE.fullmatch(commit)
        or not isinstance(base, str)
    ):
        raise PublishError("record_invalid")
    publish._branch_name(repo, base)
    if publish._origin(repo)[1].casefold() != name.casefold():
        raise PublishError("record_repository_mismatch")
    return record


def _pages(repo: sources.Repository, route: str, size: int, key: str | None = None) -> tuple[list[Any], bool]:
    """Return the rows of a paged list and whether all of them were read."""
    rows: list[Any] = []
    for page in range(1, _MAX_PAGES + 1):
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


def _checks(repo: sources.Repository, name: str, sha: str) -> dict[str, Any]:
    # filter=all keeps the earlier runs that a later run of the same check would hide.
    runs, runs_complete = _pages(repo, f"repos/{name}/commits/{sha}/check-runs?filter=all", 30, "check_runs")
    statuses, statuses_complete = _pages(repo, f"repos/{name}/commits/{sha}/statuses", 100)
    items: list[dict[str, Any]] = []
    for run in runs:
        app = run.get("app")
        done = run.get("status") == "completed"
        conclusion = (_clean(run.get("conclusion")) or "unknown") if done else None
        items.append({
            "kind": "check_run", "name": _clean(run.get("name")),
            "issuer": _clean(app.get("slug")) if isinstance(app, dict) else None,
            "conclusion": conclusion,
            "result": "pending" if not done else "passed" if conclusion in _PASSING else "failed",
        })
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
    counts = {result: sum(item["result"] == result for item in items) for result in ("failed", "pending", "passed")}
    complete = runs_complete and statuses_complete
    # A failure stays a failure: a later pass of the same commit does not remove it.
    if counts["failed"]:
        state = "failed"
    elif counts["pending"]:
        state = "pending"
    elif not complete:
        state = "unknown"
    elif not items:
        state = "none"
    elif any(item["conclusion"] == "success" for item in items):
        state = "passed"
    else:
        state = "no_success"  # everything was skipped or neutral
    order = {"failed": 0, "pending": 1, "passed": 2}
    items.sort(key=lambda item: order[item["result"]])
    return {
        "sha": sha, "state": state, "complete": complete, "counts": counts,
        "items": items[:_MAX_LISTED], "omitted": max(0, len(items) - _MAX_LISTED),
        "required_checks": "unknown",
    }


def _reviews(repo: sources.Repository, name: str, number: int, head: str) -> dict[str, Any]:
    rows, complete = _pages(repo, f"repos/{name}/pulls/{number}/reviews", 50)
    decisions: dict[str, tuple[str, bool]] = {}
    commented: set[str] = set()
    for row in rows:  # oldest first
        login, state = _login(row.get("user")), row.get("state")
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            decisions[login] = (state, row.get("commit_id") == head)
        elif state == "DISMISSED":
            decisions.pop(login, None)
        elif state == "COMMENTED":
            commented.add(login)
    changes = {login for login, (state, _) in decisions.items() if state == "CHANGES_REQUESTED"}
    approved = {login for login, (state, current) in decisions.items() if state == "APPROVED" and current}
    older = {login for login, (state, current) in decisions.items() if state == "APPROVED" and not current}
    # A later page can withdraw any of these, so an incomplete list names nobody.
    known = _people if complete else lambda _logins: None
    return {
        "complete": complete, "changes_requested": known(changes), "approved_head": known(approved),
        "approved_older_commit": known(older), "commented": known(commented),
    }


def _threads(repo: sources.Repository, name: str, number: int) -> dict[str, Any]:
    """Unresolved review threads. Anything not read completely is unknown, never none."""
    owner, repository = name.split("/", 1)
    unresolved, logins, read, cursor = 0, set(), 0, None
    complete = False
    for _ in range(_MAX_PAGES):
        args = ["api", "--hostname", "github.com", "graphql", "-f", f"query={_THREADS_QUERY}",
                "-f", f"owner={owner}", "-f", f"name={repository}", "-F", f"number={number}"]
        if cursor is not None:
            args += ["-f", f"cursor={cursor}"]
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


def _report(repo: sources.Repository, record: dict[str, Any], name: str) -> dict[str, Any]:
    number, commit, base = record["pull_request"], record["candidate_sha"], record["base"]
    pull = publish._api(repo, f"repos/{name}/pulls/{number}")
    try:
        if pull["number"] != number or pull["state"] not in ("open", "closed"):
            raise PublishError("github_request_failed")
        head, head_ref, live_base = pull["head"]["sha"], pull["head"]["ref"], pull["base"]["ref"]
        head_repo = pull["head"]["repo"]
        head_name = head_repo["full_name"] if head_repo else ""
        state = "merged" if pull["merged"] is True else pull["state"]
        draft = bool(pull["draft"])
        if not delivery._OID_RE.fullmatch(head) or not isinstance(live_base, str):
            raise PublishError("github_request_failed")
    except (KeyError, TypeError) as exc:
        raise PublishError("github_request_failed") from exc
    tip = publish._remote_tip(repo, name, base)
    revision = record.get("base_revision")
    moved = None if tip is None or not isinstance(revision, str) else tip != revision
    changes = []
    if head != commit:
        changes.append("head_changed")
    if head_ref != f"factory/{record['run_id']}" or str(head_name).casefold() != name.casefold():
        changes.append("head_branch_changed")
    if live_base != base:
        changes.append("base_changed")
    # After a merge or a close the base moves on its own, so only an open pull request counts it.
    if state == "open":
        if tip is None:
            changes.append("base_missing")
        elif moved is None:
            changes.append("base_revision_unknown")
        elif moved:
            changes.append("base_moved")
    checks = _checks(repo, name, head)
    reviews = _reviews(repo, name, number, head)
    threads = _threads(repo, name, number)
    requested = reviews["changes_requested"]
    # The first that applies. None of these says that the change may be merged.
    verdict = next(value for value, applies in (
        ("evidence_no_longer_applies", bool(changes)),
        ("merged", state == "merged"),
        ("closed", state == "closed"),
        ("checks_failed", checks["state"] == "failed"),
        ("changes_requested", bool(requested and requested["count"])),
        ("checks_pending", checks["state"] == "pending"),
        ("unknown", checks["state"] == "unknown" or not reviews["complete"] or not threads["complete"]),
        ("no_checks", checks["state"] == "none"),
        ("no_successful_checks", checks["state"] == "no_success"),
        ("unresolved_threads", bool(threads["unresolved"])),
        ("checks_passed", True),
    ) if applies)
    return {
        "run_id": record["run_id"], "repository": name, "verdict": verdict, "note": NOTE,
        "pull_request": {
            "number": number, "url": f"https://github.com/{name}/pull/{number}", "state": state, "draft": draft,
        },
        "evidence": {
            "applies": not changes, "changes": changes,
            "recorded_head": commit, "head": head,
            "recorded_base": base, "base": _clean(live_base),
            "recorded_base_revision": _clean(revision), "base_tip": tip, "base_moved": moved,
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
    deadline = time.monotonic() + (DEFAULT_TIMEOUT if timeout is None else timeout)
    delay = _FIRST_DELAY
    while True:
        report = _report(repo, record, name)
        if not wait:
            return report
        checks, opened = report["checks"], report["pull_request"]["state"] == "open"
        # Just after a push no check may be registered yet, so "none" is waited for too.
        unfinished = checks["counts"]["pending"] > 0 or (checks["state"] == "none" and opened)
        remaining = deadline - time.monotonic()
        if not unfinished or remaining <= 0:
            return {**report, "wait": {"timed_out": unfinished}}
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, _MAX_DELAY)
