"""Turn a fully passed run into a GitHub pull request, only when a person asked for it.

This is the one module that publishes. ``delivery pr-create`` asks for a terminal
confirmation each time. ``start --create-pr`` asks for it once, before the first
model call, and records that choice, signed with the operator's runtime key, in
the run directory for one day. Nothing here merges,
deletes, reopens or overwrites anything, and no token is read or stored: ``gh``
holds the operator's credentials.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from . import delivery, runtime_auth, sources
from .state import STAGES, Store


Confirmer = Callable[[str, "str | None"], None]

OPT_IN_FILE = "pr-opt-in.json"
INTENT_FILE = "pr-create.json"
_MAX_RECORD_BYTES = 65_536
_MAX_RESPONSE_BYTES = 4_194_304
_MAX_WORKFLOW_BYTES = 262_144
_TIMEOUT = 60
_MAX_TITLE = 256
OPT_IN_SECONDS = 86_400
_MIN_GIT = (2, 32)  # the first version that honours GIT_CONFIG_GLOBAL
_CHANGES_CI = (".github/workflows/", ".github/actions/")

CI_WARNING = (
    "WARNING: pushing a branch to this repository can run model-written code in its CI, "
    "with CI's permissions and secrets. A draft pull request does not prevent this."
)

# Fixed text only. Output of gh and git is never repeated: it can hold credentials.
_MESSAGES = {
    "self_host_run": "A self-host run is not published",
    "stages_not_passed": "All eight stages must have passed, each with a PASS review",
    "approval_missing": "An operator approval of this run is missing or stale",
    "origin_not_github": "origin must be one github.com repository",
    "gh_unavailable": "gh was not found on PATH outside the repository",
    "gh_not_authenticated": "gh is not authenticated for github.com",
    "github_request_failed": "A GitHub request failed",
    "repository_mismatch": "GitHub reports a different repository than origin names",
    "base_invalid": "The base branch name is invalid",
    "base_missing": "The base branch does not exist on GitHub",
    "base_moved": "The base branch tip is not the commit this run was pinned to; start a new run",
    "candidate_mismatch": "The candidate is not a single commit on the pinned revision with the verified tree",
    "title_required": "This run has no live GitHub Issue title; give --title",
    "title_invalid": "The title is empty or too long",
    "secret_in_text": "The title or body matches a secret pattern",
    "remote_ref_exists": "The branch already exists on GitHub and this run did not push it",
    "push_failed": "The push was refused or could not be completed",
    "pr_closed": "A pull request from this branch was already closed or merged",
    "pr_mismatch": "An open pull request from this branch has another base or head",
    "pr_create_failed": "The pull request could not be created",
    "pr_unverified": "The pull request could not be read back as requested",
    "changed_during_confirmation": "The run or the repository changed during the confirmation",
    "record_invalid": "A saved pull request record of this run is invalid",
    "record_not_saved": "A pull request record could not be saved",
    "opt_in_at_creation": "--create-pr is chosen when a run is created, not for a saved run",
    "opt_in_unsupported": "--create-pr cannot be used with --self-host-grant or --issue-fixture",
    "origin_changed": "origin differs from the one recorded when the run was started",
    "visibility_changed": "The repository visibility differs from the one shown when the run was started",
    "signing_key_unavailable": "--create-pr needs the operator's runtime key, which needs macOS or Linux and "
    "a private key directory outside the repository",
    "opt_in_invalid": "The saved publication choice was not written by the confirmation at the start of this run",
    "opt_in_expired": "The publication choice is more than 24 hours old",
    "title_changed": "The title differs from the one shown when the run was started",
    "issue_unavailable": "The Issue could not be read",
    "issue_repository_mismatch": "The Issue belongs to another repository than origin",
    "git_too_old": "Publishing needs Git 2.32 or later",
    "draft_unsupported": "This repository does not support draft pull requests; "
    "run delivery pr-create with --ready",
    "base_changed": "The default branch or pinned revision differs from the one recorded when the run was started",
    "high_risk_needs_notice": "The high-risk approval was not given with the publication notice",
    "ci_files_changed": "The change edits CI workflows or actions, so a person must look at it first",
    "pr_record_missing": "This run has no pull request record; delivery pr-create creates one",
    "pr_record_outdated": "The pull request record has no base; while the pull request is open, "
    "run delivery pr-create again (with --base if it is not the default branch) to complete it",
    "record_repository_mismatch": "origin differs from the repository of the recorded pull request",
    "timeout_invalid": "--timeout needs --wait and must be between 1 and 21600 seconds",
}


class PublishError(ValueError):
    """A refusal with a fixed reason code and a fixed message."""

    def __init__(self, reason_code: str):
        super().__init__(_MESSAGES[reason_code])
        self.reason_code = reason_code


def _push_target(repository: str) -> tuple[str, str]:
    """Return the push URL and its only allowed protocol.

    Tests replace this function in their own process to use a local bare
    repository. No option, environment variable or file changes it.
    """
    return f"https://github.com/{repository}.git", "https"


def _gh_path(repo: sources.Repository) -> str:
    found = shutil.which("gh")
    if found is None or not os.path.isabs(found):
        raise PublishError("gh_unavailable")
    resolved = Path(found).resolve()
    if any(root is not None and resolved.is_relative_to(root) for root in (repo.root, repo.main_root)):
        raise PublishError("gh_unavailable")
    return found


def _run_gh(repo: sources.Repository, *args: str, body: bytes | None = None) -> tuple[int, bytes]:
    environment = os.environ.copy()
    # GH_DEBUG prints request headers; GH_HOST and GH_REPO change the destination.
    for key in ("GH_DEBUG", "DEBUG", "GH_HOST", "GH_REPO"):
        environment.pop(key, None)
    environment["GH_PROMPT_DISABLED"] = "1"
    gh = _gh_path(repo)
    try:
        with tempfile.TemporaryDirectory(prefix="factory-gh-") as directory:
            result = subprocess.run(
                [gh, *args], cwd=directory, env=environment, input=body,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_TIMEOUT, check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError("github_request_failed") from exc
    return result.returncode, result.stdout


def _api(repo: sources.Repository, route: str, *, post: dict[str, Any] | None = None) -> Any:
    args = ["api", "--hostname", "github.com"]
    body = None
    if post is not None:
        args += ["--method", "POST", "--input", "-"]
        body = json.dumps(post).encode("utf-8")
    code, output = _run_gh(repo, *args, route, body=body)
    reason = "github_request_failed" if post is None else "pr_create_failed"
    if code != 0 or len(output) > _MAX_RESPONSE_BYTES:
        # Only this fixed sentence is looked for; the response is never repeated.
        if post is not None and b"Draft pull requests are not supported" in output:
            reason = "draft_unsupported"
        raise PublishError(reason)
    try:
        return json.loads(output.decode("utf-8", "strict"))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise PublishError(reason) from exc


def _origin(repo: sources.Repository) -> tuple[str, str]:
    """Return the raw origin URL and the owner/name it names."""
    try:
        identity = sources._github_origin(repo)
        raw = sources.git_run(repo.root, "config", "--get-all", "remote.origin.url", check=False)
        url = raw.stdout.decode("utf-8", "strict").strip()
    except (sources.SourceError, UnicodeError) as exc:
        raise PublishError("origin_not_github") from exc
    if identity is None:
        raise PublishError("origin_not_github")
    return url, f"{identity[0]}/{identity[1]}"


def _github_repository(repo: sources.Repository, name: str) -> dict[str, str]:
    if _run_gh(repo, "auth", "status", "--hostname", "github.com")[0] != 0:
        raise PublishError("gh_not_authenticated")
    value = _api(repo, f"repos/{name}")
    if not isinstance(value, dict):
        raise PublishError("github_request_failed")
    full_name = value.get("full_name")
    default = value.get("default_branch")
    visibility = value.get("visibility")
    if not isinstance(full_name, str) or full_name.casefold() != name.casefold():
        raise PublishError("repository_mismatch")
    if not isinstance(default, str) or not isinstance(visibility, str) or visibility not in {
        "public", "private", "internal"
    }:
        raise PublishError("github_request_failed")
    return {"full_name": full_name, "default_branch": default, "visibility": visibility}


def _branch_name(repo: sources.Repository, value: str) -> str:
    if not value or len(value) > 200 or value.startswith("-") or not value.isprintable():
        raise PublishError("base_invalid")
    try:
        sources.git_run(repo.root, "check-ref-format", f"refs/heads/{value}")
    except sources.SourceError as exc:
        raise PublishError("base_invalid") from exc
    return value


def _remote_tip(repo: sources.Repository, name: str, branch_name: str) -> str | None:
    rows = _api(repo, f"repos/{name}/git/matching-refs/heads/{quote(branch_name, safe='/')}")
    if not isinstance(rows, list):
        raise PublishError("github_request_failed")
    for row in rows:
        if isinstance(row, dict) and row.get("ref") == f"refs/heads/{branch_name}":
            sha = row.get("object", {}).get("sha") if isinstance(row.get("object"), dict) else None
            if not isinstance(sha, str) or not delivery._OID_RE.fullmatch(sha):
                raise PublishError("github_request_failed")
            return sha
    return None


def _read_record(store: Store, run_id: str, name: str) -> dict[str, Any] | None:
    path = store.run_dir(run_id) / name
    if not path.exists() and not path.is_symlink():
        return None
    try:
        value = delivery._checked_json(path, _MAX_RECORD_BYTES, "Pull request record")
    except delivery.DeliveryError as exc:
        raise PublishError("record_invalid") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("run_id") != run_id:
        raise PublishError("record_invalid")
    return value


def _write_record(store: Store, run_id: str, name: str, value: dict[str, Any]) -> None:
    directory = store.run_dir(run_id)
    try:
        # mkstemp creates the file with mode 0600.
        descriptor, temporary = tempfile.mkstemp(prefix=f".{name}.", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / name)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except OSError as exc:
        raise PublishError("record_not_saved") from exc


def _git_bytes(repo: sources.Repository, *args: str) -> bytes:
    try:
        return sources.git_run(repo.root, *args).stdout
    except sources.SourceError as exc:
        raise PublishError("candidate_mismatch") from exc


def _changed_files(repo: sources.Repository, base: str, commit: str) -> list[tuple[str, str]]:
    raw = _git_bytes(repo, "diff-tree", "-r", "-z", "--no-renames", "--name-status", base, commit)
    parts = raw.decode("utf-8", "replace").split("\0")[:-1]
    return list(zip(parts[::2], parts[1::2]))


def _passed_run(
    repo: sources.Repository, store: Store, run_id: str, scenario_sha256: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Every local gate. Return the saved state and the current receipt."""
    state = store.load(run_id)
    if state.get("self_host_scope") is not None:
        raise PublishError("self_host_run")
    for stage in STAGES:
        record = state.get("stages", {}).get(stage)
        review = state.get("reviews", {}).get(stage)
        if (
            not isinstance(record, dict) or record.get("status") != "passed"
            or not isinstance(review, dict) or review.get("verdict") != "PASS"
        ):
            raise PublishError("stages_not_passed")
        if Store.operator_approval_status(state, stage) not in {"approved", "not_required"}:
            raise PublishError("approval_missing")
    receipt = delivery.create_receipt(repo, store, run_id, scenario_sha256=scenario_sha256)
    identity = receipt["identity"]
    commit = identity["candidate_sha"]
    headers = _git_bytes(repo, "cat-file", "commit", commit).split(b"\n\n", 1)[0].split(b"\n")
    parents = [line[7:] for line in headers if line.startswith(b"parent ")]
    if (
        len(commit) != 40
        or parents != [state["revision"].encode("ascii")]
        or headers[0] != b"tree " + identity["candidate_tree"].encode("ascii")
    ):
        raise PublishError("candidate_mismatch")
    return state, receipt


def _no_mentions(text: str) -> str:
    return text.replace("@", "\uff20")


def _inert(text: str) -> str:
    """Keep Issue text from linking or closing anything, or from switching CI off."""
    text = re.sub(r"(?i)(?:\bhttps?://|\bwww\.|\bgithub\.com/)\S*", "(link)", text)
    text = re.sub(r"#(?=\d)", "\uff03", text)  # #N and owner/repo#N
    text = re.sub(r"(?i)\b(GH)-(?=\d)", "\\1\u2011", text)
    text = re.sub(r"(?i)\[([^\[\]]*\b(?:ci|skip|actions)\b[^\[\]]*)\]", r"(\1)", text)
    return re.sub(r"(?i)\*+\s*(NO_CI)\s*\*+", r"\1", text)


def _no_final_keyword(text: str) -> str:
    """A closing keyword at the end would stand right before the appended (#N)."""
    return re.sub(r"(?i)\b(close[sd]?|fix(?:es|ed)?|resolve[sd]?)(\s*:?)$", r"\1\2.", text)


def _live_issue(state: dict[str, Any]) -> dict[str, Any] | None:
    issue = state.get("issue")
    return issue if isinstance(issue, dict) and issue.get("source_kind") == "github_read_only" else None


def _title(state: dict[str, Any], given: str | None, repository: str) -> tuple[str, int | None]:
    issue = _live_issue(state)
    number = None
    if issue is not None:
        if str(issue.get("repository")).casefold() == repository.casefold():
            number = issue["number"]
        elif given is None:
            raise PublishError("issue_repository_mismatch")
    live = number is not None
    if given is not None:
        text = given
    elif live and isinstance(issue.get("title"), str):
        text = issue["title"]
    else:
        raise PublishError("title_required")
    if sources._contains_obvious_secret(text):
        raise PublishError("secret_in_text")
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    suffix = f" (#{number})" if given is None else ""
    if not text or (given is not None and len(text) > _MAX_TITLE):
        raise PublishError("title_invalid")
    if given is None:
        # Cut after _inert, which can lengthen the text, and leave room for the period.
        text = _no_final_keyword(_inert(text)[: _MAX_TITLE - len(suffix) - 1].rstrip())
    return _no_mentions(text[: _MAX_TITLE - len(suffix)].rstrip() + suffix), number


def _body(
    state: dict[str, Any], receipt: dict[str, Any], base: str, number: int | None, test_waived: bool
) -> str:
    """Build the body from an allowlist. No Issue, review, report or log text."""
    identity = receipt["identity"]
    verification = receipt["verification"]
    lines = [] if number is None else [f"Refs #{number}", ""]
    lines += [
        "Created by Factory from a verified run.",
        "",
        f"- Run: {identity['run_id']}",
        f"- Base: {base} at {identity['base_revision']}",
        f"- Candidate commit: {identity['candidate_sha']}",
        f"- Candidate tree: {identity['candidate_tree']}",
        f"- Receipt SHA-256: {receipt['receipt_sha256']}",
        f"- Change risk: {verification['change_risk']['report']['band']}",
        "",
        "Checks:",
        *(
            f"- {row['kind']}/{row['id']}: {'passed' if row['passed'] else 'failed'}"
            for row in verification["checks"]
        ),
        # Only the fact: the waive reason and any test output stay private.
        *(["- Repository test before review: waived by the recipe"] if test_waived else []),
        "",
        "Stage reviews:",
        *(f"- {stage}: {state['reviews'][stage]['verdict']}" for stage in STAGES),
        "",
        "Not merged by Factory; human review required.",
    ]
    return _no_mentions("\n".join(lines))


def _find_pull(repo: sources.Repository, name: str, head: str, base: str, commit: str) -> dict[str, Any] | None:
    """Return the open pull request that already is this one; refuse any other use of the branch."""
    owner = name.split("/", 1)[0]
    rows = _api(repo, f"repos/{name}/pulls?head={owner}:{head}&state=all&per_page=100")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise PublishError("github_request_failed")
    opened = [row for row in rows if row.get("state") == "open"]
    for row in opened:
        if _pull_matches(row, name, head, base, commit):
            return row
    if opened:
        raise PublishError("pr_mismatch")
    if rows:
        raise PublishError("pr_closed")
    return None


def _pull_matches(value: Any, name: str, head: str, base: str, commit: str) -> bool:
    try:
        return (
            type(value["number"]) is int
            and value["head"]["ref"] == head
            and value["head"]["sha"] == commit
            and value["head"]["repo"]["full_name"].casefold() == name.casefold()
            and value["base"]["ref"] == base
        )
    except (KeyError, TypeError, AttributeError):
        return False


def _require_git() -> None:
    try:
        result = subprocess.run(
            ["git", "--version"], env={k: v for k, v in os.environ.items() if not k.startswith("GIT_TRACE")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError("git_too_old") from exc
    match = re.search(rb"(\d+)\.(\d+)", result.stdout)
    if match is None or (int(match[1]), int(match[2])) < _MIN_GIT:
        raise PublishError("git_too_old")


def _push(repo: sources.Repository, repository: str, commit: str, ref: str) -> None:
    """Push one commit to a branch that must not exist, from a repository of our own.

    The temporary repository borrows the objects only, so no configuration or hook
    of the target repository applies (url rewrites, pushurl, proxies, helpers).
    Global and system git configuration are ignored too.
    """
    _require_git()
    url, protocol = _push_target(repository)
    keep = {"GIT_EXEC_PATH", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH"}
    environment = {
        key: value for key, value in os.environ.items()
        if (not key.startswith("GIT_") or key in keep) and key != "SSH_ASKPASS"
    }
    environment.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
    )
    helper = f"!{shlex.quote(_gh_path(repo))} auth git-credential"

    def git(*args: str) -> int:
        return subprocess.run(
            ["git", *args], cwd=directory, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_TIMEOUT * 5, check=False,
        ).returncode

    try:
        with tempfile.TemporaryDirectory(prefix="factory-push-") as directory:
            if git("init", "--bare", "--quiet", "--template=", "push.git") != 0:
                raise PublishError("push_failed")
            bare = Path(directory) / "push.git"
            (bare / "objects" / "info").mkdir(parents=True, exist_ok=True)
            (bare / "objects" / "info" / "alternates").write_text(
                f"{repo.common_dir / 'objects'}\n", encoding="utf-8")
            shallow = repo.common_dir / "shallow"
            if shallow.is_file():
                shutil.copyfile(shallow, bare / "shallow")
            settings = (
                f"core.hooksPath={os.devnull}", "credential.helper=", f"credential.helper={helper}",
                "core.askPass=", "http.followRedirects=false", "http.sslVerify=true",
                "protocol.allow=never", f"protocol.{protocol}.allow=always",
            )
            options = [part for setting in settings for part in ("-c", setting)]
            # The lease with an empty expected value means "only if the ref does not exist".
            # Without it, a plain push would fast-forward an existing branch.
            if git(
                "--git-dir=push.git", *options, "push", "--no-verify", "--porcelain",
                "--no-follow-tags", "--no-recurse-submodules", f"--force-with-lease={ref}:",
                url, f"{commit}:{ref}",
            ) != 0:
                raise PublishError("push_failed")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError("push_failed") from exc


def _opt_in_mac(repo: sources.Repository, record: dict[str, Any], *, create: bool = False) -> str | None:
    """Sign a publication choice with the operator's key, which lies outside the repository.

    A file written by hand or copied from another run or repository does not match.
    Any process that runs as the operator can read the key, so this is no barrier
    against such a process.
    """
    try:
        key = runtime_auth.load_key(
            repo_root=repo.root, state_dir=repo.state_dir,
            protected=(repo.common_dir, repo.main_root), create=create,
        )
        if key is None:
            return None
        payload = {
            "purpose": "factory-publish-opt-in",
            "repo_id": runtime_auth.repository_identity(repo.root, repo.common_dir),
            "record": {name: value for name, value in record.items() if name != "mac"},
        }
    except (OSError, ValueError):
        return None
    return hmac.new(key, json.dumps(payload, sort_keys=True).encode("utf-8"), hashlib.sha256).hexdigest()


def _usable_opt_in(repo: sources.Repository, record: dict[str, Any]) -> str | None:
    """Return why a saved choice cannot be used, or None."""
    mac = _opt_in_mac(repo, record)
    if mac is None or not isinstance(record.get("mac"), str) or not hmac.compare_digest(
        mac.encode("ascii"), record["mac"].encode("utf-8", "replace")
    ):
        return "opt_in_invalid"
    confirmed = record.get("confirmed_at")
    if type(confirmed) is not int or not -60 <= time.time() - confirmed <= OPT_IN_SECONDS:
        return "opt_in_expired"
    return None


def _check_opt_in(
    repo: sources.Repository, opt_in: dict[str, Any], state: dict[str, Any], receipt: dict[str, Any]
) -> None:
    """Extra conditions for publishing without a confirmation at that moment."""
    refused = _usable_opt_in(repo, opt_in)
    if refused is not None:
        raise PublishError(refused)
    url, configured = _origin(repo)
    if url != opt_in.get("origin_url") or configured.casefold() != str(opt_in.get("repository")).casefold():
        raise PublishError("origin_changed")
    if state["revision"] != opt_in.get("revision"):
        raise PublishError("base_changed")
    if receipt["verification"]["change_risk"]["approval"] != "not_required":
        approval = state.get("risk_approvals", {}).get("implement")
        if opt_in.get("notice_approval_sha256") != delivery.canonical_sha256(approval):
            raise PublishError("high_risk_needs_notice")
    changed = _changed_files(repo, state["revision"], receipt["identity"]["candidate_sha"])
    if any(path.casefold().startswith(_CHANGES_CI) for _status, path in changed):
        raise PublishError("ci_files_changed")


def create_pr(
    repo: sources.Repository,
    store: Store,
    run_id: str,
    *,
    confirm: Confirmer | None = None,
    opt_in: dict[str, Any] | None = None,
    scenario_sha256: str | None = None,
    base: str | None = None,
    title: str | None = None,
    ready: bool = False,
) -> dict[str, Any]:
    """Push the reviewed commit and open its pull request, or return the open one.

    Exactly one authority is needed: ``confirm`` asks a person now, ``opt_in`` is
    the record of a person's answer when the run was started.
    """
    if (confirm is None) == (opt_in is None):
        raise PublishError("record_invalid")

    def gather() -> dict[str, Any]:
        state, receipt = _passed_run(repo, store, run_id, scenario_sha256)
        if opt_in is not None:
            _check_opt_in(repo, opt_in, state, receipt)
        _require_git()
        github = _github_repository(repo, _origin(repo)[1])
        if opt_in is not None and github["visibility"] != opt_in.get("visibility"):
            raise PublishError("visibility_changed")
        if opt_in is not None and github["default_branch"] != opt_in.get("default_branch"):
            raise PublishError("base_changed")
        target = opt_in.get("base") if opt_in is not None else base
        tested = store.get_artifact(run_id, "implement").get("repository_test")
        return {
            "state": state, "receipt": receipt, "github": github,
            "test_waived": isinstance(tested, dict) and tested.get("status") == "waived",
            "base": _branch_name(repo, target or github["default_branch"]),
        }

    current = gather()
    name = current["github"]["full_name"]
    target = current["base"]
    head = f"factory/{run_id}"
    ref = f"refs/heads/{head}"
    revision = current["state"]["revision"]
    commit = current["receipt"]["identity"]["candidate_sha"]

    def result(pull: dict[str, Any], *, existing: bool) -> dict[str, Any]:
        url = pull.get("html_url")
        if not isinstance(url, str) or not url.startswith("https://github.com/"):
            raise PublishError("pr_unverified")
        try:
            moved: bool | None = _remote_tip(repo, name, target) != revision
        except PublishError:
            moved = None  # the pull request exists; this lookup only adds information
        return {
            "run_id": run_id, "repository": name, "base": target, "head": head, "candidate_sha": commit,
            "number": pull["number"], "url": url, "draft": bool(pull.get("draft")), "existing": existing,
            "base_moved": moved,
        }

    def absent_or_ours() -> bool:
        """Tell whether the push is still needed; refuse a branch that is not ours."""
        tip = _remote_tip(repo, name, head)
        if tip is None:
            return True
        intent = _read_record(store, run_id, INTENT_FILE)
        if tip != commit or intent is None or intent.get("repository") != name or intent.get("candidate_sha") != commit:
            raise PublishError("remote_ref_exists")
        return False

    def check_base() -> None:
        tip = _remote_tip(repo, name, target)
        if tip is None:
            raise PublishError("base_missing")
        if tip != revision:
            raise PublishError("base_moved")

    pull = _find_pull(repo, name, head, target, commit)
    if pull is not None:
        found = result(pull, existing=True)
        _remember(store, run_id, name, commit, pull["number"], target, revision)
        return found
    check_base()
    absent_or_ours()
    text, number = _title(current["state"], title, name)
    if opt_in is not None and opt_in.get("title") not in (None, text):
        raise PublishError("title_changed")
    body = _body(current["state"], current["receipt"], target, number, current["test_waived"])
    if sources._contains_obvious_secret(text) or sources._contains_obvious_secret(body):
        raise PublishError("secret_in_text")

    if confirm is not None:
        files = "\n".join(f"  {status} {path}" for status, path in _changed_files(repo, revision, commit))
        confirm(
            f"push and create a pull request for run {run_id}",
            f"{CI_WARNING}\n\nRepository: {name}\nVisibility: {current['github']['visibility']}\n"
            f"Base: {target} at {revision}\nCommit to push: {commit}\nBranch: {head}\n"
            f"Pull request: {'ready for review' if ready else 'draft'}\n"
            f"Change risk: {current['receipt']['verification']['change_risk']['report']['band']}\n"
            f"Changed files:\n{files}\n\nTitle:\n{text}\n\nBody:\n{body}",
        )
        after = gather()
        if (
            after["receipt"] != current["receipt"] or after["base"] != target
            or after["github"] != current["github"] or _title(after["state"], title, name)[0] != text
        ):
            raise PublishError("changed_during_confirmation")
        check_base()

    push_needed = absent_or_ours()
    _write_record(store, run_id, INTENT_FILE, {
        "schema_version": 1, "run_id": run_id, "repository": name, "base": target,
        "base_revision": revision, "candidate_sha": commit,
        "receipt_sha256": current["receipt"]["receipt_sha256"], "draft": not ready,
    })
    if push_needed:
        _push(repo, name, commit, ref)
    if _remote_tip(repo, name, head) != commit:
        raise PublishError("push_failed")
    try:
        created = _api(repo, f"repos/{name}/pulls", post={
            "title": text, "body": body, "head": head, "base": target, "draft": not ready,
        })
    except PublishError:
        # The request may have reached GitHub, or another process created it first.
        pull = _find_pull(repo, name, head, target, commit)
        if pull is None:
            raise
        _remember(store, run_id, name, commit, pull["number"], target, revision)
        return result(pull, existing=True)
    if not isinstance(created, dict) or type(created.get("number")) is not int:
        raise PublishError("pr_unverified")
    pull = _api(repo, f"repos/{name}/pulls/{created['number']}")
    if not _pull_matches(pull, name, head, target, commit):
        raise PublishError("pr_unverified")
    _remember(store, run_id, name, commit, pull["number"], target, revision)
    return result(pull, existing=False)


def _remember(
    store: Store, run_id: str, repository: str, commit: str, number: int, base: str, revision: str
) -> None:
    intent = _read_record(store, run_id, INTENT_FILE) or {"schema_version": 1, "run_id": run_id}
    intent.update(
        repository=repository, candidate_sha=commit, pull_request=number, base=base, base_revision=revision)
    _write_record(store, run_id, INTENT_FILE, intent)


def with_status_command(result: dict[str, Any], repo_argument: Any) -> dict[str, Any]:
    """Add the read-only command that follows up the pull request."""
    command = f"factory delivery pr-status --repo {shlex.quote(str(repo_argument))} --run {result['run_id']}"
    return {**result, "status_command": command}


# The opt-in chosen when a run is created.


def _ci_workflows(repo: sources.Repository, revision: str) -> list[str]:
    """Best effort: workflow files whose ``on:`` block names an event that publishing can cause."""
    listing = _git_bytes(repo, "ls-tree", "-r", "-z", "--name-only", revision, "--", ".github/workflows")
    found = []
    for path in listing.decode("utf-8", "replace").split("\0"):
        if not path.casefold().endswith((".yml", ".yaml")):
            continue
        blob = _git_bytes(repo, "cat-file", "blob", f"{revision}:{path}")[:_MAX_WORKFLOW_BYTES]
        text = re.sub(r"(?m)(^|\s)#.*$", "", blob.decode("utf-8", "replace"))
        block = re.search(r"""(?ms)^["']?on["']?[ \t]*:(.*?)(?=^[^\s#-]|\Z)""", text)
        # A file whose triggers cannot be found is listed, not left out.
        if block is None or re.search(r"\b(push|pull_request|pull_request_target|create|workflow_run)\b", block.group(1)):
            found.append(path)
    return found


def before_new_run(args: Any, repo: sources.Repository, confirm: Confirmer) -> dict[str, Any] | None:
    """Check and confirm ``--create-pr`` before a run exists and before any model call."""
    if not getattr(args, "create_pr", False):
        if getattr(args, "pr_base", None) is not None:
            raise ValueError("--pr-base needs --create-pr")
        return None
    if getattr(args, "self_host_grant", None) is not None or getattr(args, "issue_fixture", None) is not None:
        raise PublishError("opt_in_unsupported")
    # Create the key now, so that a failure comes before the confirmation and before a run exists.
    if not runtime_auth.supported() or _opt_in_mac(repo, {}, create=True) is None:
        raise PublishError("signing_key_unavailable")
    _require_git()
    url, configured = _origin(repo)
    github = _github_repository(repo, configured)
    base = _branch_name(repo, args.pr_base or github["default_branch"])
    revision = repo.revision
    tip = _remote_tip(repo, github["full_name"], base)
    if tip is None:
        raise PublishError("base_missing")
    if tip != revision:
        raise PublishError("base_moved")
    title = None
    if getattr(args, "issue", None) is not None:
        try:
            issue = sources.read_issue(repo, args.issue)
        except sources.SourceError as exc:
            raise PublishError("issue_unavailable") from exc
        title = _title({"issue": {**issue, "source_kind": "github_read_only"}}, None, github["full_name"])[0]
    workflows = "\n".join(f"  {path}" for path in _ci_workflows(repo, revision)) or "  (none found)"
    confirm(
        "push and create a draft pull request when this run passes",
        f"{CI_WARNING}\n\nRepository: {github['full_name']}\nVisibility: {github['visibility']}\n"
        f"Base: {base} at {revision}\n"
        "Workflow files that a push to factory/*, a new branch or a pull request may trigger (best effort: branch and "
        f"path filters are not evaluated, and CI outside these files is not listed):\n{workflows}\n\n"
        "If every stage of this run passes, Factory pushes the reviewed commit and creates a draft pull "
        "request without asking again, within 24 hours from now. The body lists only run identifiers, "
        "check outcomes, risk and review verdicts.\n"
        + (f"Title: {title}" if title is not None else
           "Title: not known yet; it will be made from the title of the Issue bound later."),
    )
    return {
        "visibility": github["visibility"], "title": title, "confirmed_at": int(time.time()),
        "schema_version": 1, "origin_url": url, "repository": github["full_name"],
        "default_branch": github["default_branch"], "base": base, "revision": revision,
    }


def after_new_run(args: Any, repo: sources.Repository, run_id: str, opt_in: dict[str, Any] | None) -> None:
    args.run = run_id  # after_command needs to know the run this command created
    if opt_in is None:
        return
    store = Store(repo.state_dir)
    if store.load(run_id)["revision"] != opt_in["revision"]:
        raise PublishError("base_changed")
    _save_opt_in(repo, store, run_id, {**opt_in, "run_id": run_id})


def _save_opt_in(repo: sources.Repository, store: Store, run_id: str, record: dict[str, Any]) -> None:
    mac = _opt_in_mac(repo, record)
    if mac is None:
        raise PublishError("record_not_saved")
    _write_record(store, run_id, OPT_IN_FILE, {**record, "mac": mac})


def refuse_saved_run(args: Any) -> None:
    if getattr(args, "create_pr", False) or getattr(args, "pr_base", None) is not None:
        raise PublishError("opt_in_at_creation")


def _saved_opt_in(repo: sources.Repository, run_id: str) -> dict[str, Any] | None:
    """Return the opt-in of this run, or None for a run that has none (or does not exist)."""
    try:
        path = Store(repo.state_dir).run_dir(run_id) / OPT_IN_FILE
        if not path.exists() and not path.is_symlink():
            return None
    except Exception:
        return None  # the command itself reports an unknown or unreadable run
    return _read_record(Store(repo.state_dir), run_id, OPT_IN_FILE)


def approval_notice(repo: sources.Repository, run_id: str) -> str | None:
    """Text for the approval screen of a run that will publish by itself."""
    opt_in = _saved_opt_in(repo, run_id)
    if opt_in is None or _usable_opt_in(repo, opt_in) is not None:
        return None
    return (
        f"{CI_WARNING}\nThis run was started with --create-pr. After this approval, once every stage has "
        f"passed, Factory pushes the commit to {opt_in.get('repository')} and creates a draft pull request "
        f"against {opt_in.get('base')} without asking again."
    )


def record_notice(repo: sources.Repository, run_id: str, notice: str | None) -> None:
    """Bind the shown notice to the risk approval that was just saved."""
    if notice is None:
        return
    store = Store(repo.state_dir)
    approval = store.load(run_id).get("risk_approvals", {}).get("implement")
    opt_in = _read_record(store, run_id, OPT_IN_FILE)
    # Never sign a record that was not already signed.
    if opt_in is not None and _usable_opt_in(repo, opt_in) is None and isinstance(approval, dict):
        opt_in["notice_approval_sha256"] = delivery.canonical_sha256(approval)
        _save_opt_in(repo, store, run_id, opt_in)


def _manual_command(args: Any, repo: sources.Repository, run_id: str, reason: str) -> str:
    """The delivery pr-create command that finishes this run, with the options it needs."""
    command = f"factory delivery pr-create --repo {shlex.quote(str(args.repo))} --run {run_id}"
    live, scenario_used = False, False
    try:
        store = Store(repo.state_dir)
        live = _live_issue(store.load(run_id)) is not None
        scenario_used = store.get_artifact(run_id, "preview").get("operator_scenario_sha256") is not None
    except Exception:
        pass
    if not live or reason in {"title_required", "title_invalid", "secret_in_text", "issue_repository_mismatch"}:
        command += " --title TITLE"
    scenario = getattr(args, "holdout_scenario", None)
    if scenario is not None:
        command += f" --holdout-scenario {shlex.quote(str(scenario))}"
    elif scenario_used:
        command += " --holdout-scenario PATH"
    return command + (" --ready" if reason == "draft_unsupported" else "")


def after_command(args: Any) -> None:
    """Publish an opted-in run that this command completed. The run's result never changes.

    Only ``start``, ``stage``, ``issue`` and ``approval approve`` call this; queue
    dispatch does not. A failure leaves the run passed for ``delivery pr-create``.
    """
    run_id = getattr(args, "run", None)
    if run_id is None or not (
        args.command in {"start", "stage", "issue"}
        or (args.command == "approval" and args.approval_action == "approve")
    ):
        return
    try:
        repo = sources.Repository(args.repo)
    except Exception:
        return
    try:
        opt_in = _saved_opt_in(repo, run_id)
        if opt_in is None:
            return
        store = Store(repo.state_dir)
        state = store.load(run_id)
        if any(state["stages"][stage]["status"] != "passed" for stage in STAGES) or store.waits_for_approval(state):
            return
        intent = _read_record(store, run_id, INTENT_FILE)
        if intent is not None and "pull_request" in intent:
            return
        scenario = getattr(args, "holdout_scenario", None)
        digest = None if scenario is None else delivery.load_holdout_scenario(scenario, repo.root)["sha256"]
        report: dict[str, Any] = with_status_command(
            create_pr(repo, store, run_id, opt_in=opt_in, scenario_sha256=digest), args.repo)
    except Exception as exc:
        report = {
            "run_id": run_id,
            "created": False,
            "reason_code": getattr(exc, "reason_code", None) or "not_created",
            "message": f"{exc}." if isinstance(exc, (PublishError, delivery.DeliveryError)) else
            "The pull request was not created.",
        }
        report["next_action"] = _manual_command(args, repo, run_id, report["reason_code"])
    print(json.dumps({"create_pr": report}, ensure_ascii=False), file=sys.stderr, flush=True)
