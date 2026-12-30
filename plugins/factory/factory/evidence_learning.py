"""Private, operator-approved prefetch policies learned from validated local runs.

This module deliberately keeps policy activation separate from observation and
proposal. Runtime use is read-only and fails closed: absent, stale, malformed,
unapproved, or out-of-scope policy data leaves the ordinary review payload
unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import sources, storage
from .sources import Repository
from .state import StateError, Store, _digest as _state_digest


POLICY_SCHEMA_VERSION = 1
CATALOG_VERSION = 1
_MAX_POLICY_BYTES = 32_768
_MAX_PATHS = 1
_MAX_MATCH_TERMS = 3
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_EVIDENCE_ID_RE = re.compile(r"ev-[0-9a-f]{56}\Z")
_AUDIT_PREFIX = "evidence_retry_audit_json:"
_STOPWORDS = frozenset(
    {
        "add",
        "change",
        "feature",
        "fix",
        "implement",
        "issue",
        "remove",
        "review",
        "support",
        "update",
    }
)
_POLICY_FILENAME = "active.json"
_PROPOSAL_FILENAME = "proposal.json"
_HISTORY_FILENAME = "history.json"
_HISTORY_LIMIT = 32
_PREFETCH_AUDIT_PREFIX = "learned_prefetch_audit_json:"


def _default_policy_dir() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif os.name == "nt":
        configured = os.environ.get("LOCALAPPDATA")
        base = Path(configured) if configured else home / "AppData" / "Local"
    else:
        configured = os.environ.get("XDG_CONFIG_HOME")
        base = Path(configured) if configured else home / ".config"
    if not base.is_absolute():
        raise ValueError("operator policy storage base must be absolute")
    return base / "dark-factory" / "evidence-learning"


DEFAULT_POLICY_DIR = _default_policy_dir()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8", "strict")).hexdigest()


def _operator_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("operator name is invalid")
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > 80
        or any(ord(char) < 32 or ord(char) == 127 for char in normalized)
    ):
        raise ValueError("operator name is invalid")
    return normalized


def _repository_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if (
        not candidate
        or len(candidate) > 200
        or candidate != value
        or any(ord(char) < 32 or ord(char) == 127 for char in candidate)
    ):
        return None
    return candidate


def _issue_title_terms(issue: Any) -> set[str]:
    title = issue.get("title") if isinstance(issue, dict) else None
    if not isinstance(title, str):
        return set()
    return {
        hashlib.sha256(("evidence-learning-v1:" + term).encode("utf-8")).hexdigest()
        for term in re.findall(r"[\w.-]{3,64}", title.casefold(), flags=re.UNICODE)
        if term not in _STOPWORDS and not term.isdecimal()
    }


def _private_directory(
    value: Path,
    *,
    create: bool = False,
    repo_root: Path | None = None,
) -> Path:
    if not isinstance(value, Path) or not value.is_absolute():
        raise ValueError("policy directory must be an absolute path")
    resolved = value.resolve(strict=False)
    if repo_root is not None:
        candidate = repo_root.resolve(strict=True)
        main_root = storage.other_main_worktree(candidate)
        if resolved == candidate or candidate in resolved.parents or (main_root and resolved.is_relative_to(main_root)):
            raise ValueError("policy storage must be outside the candidate repository")
    if create:
        resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = resolved.lstat()
    except FileNotFoundError:
        if create:
            raise ValueError("policy directory could not be created")
        return resolved
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("policy directory is not a regular directory")
    if os.name != "nt":
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("policy directory must be private and operator-owned")
    return resolved


def _check_private_file(path: Path, info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("policy file is not a regular file")
    if info.st_size > _MAX_POLICY_BYTES:
        raise ValueError("policy file exceeds its size limit")
    if os.name != "nt":
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("policy file must be private and operator-owned")


def _read_private_json(directory: Path, filename: str) -> dict[str, Any] | None:
    path = directory / filename
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    _check_private_file(path, before)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        after = os.fstat(descriptor)
        _check_private_file(path, after)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("policy file changed while opening")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_POLICY_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > _MAX_POLICY_BYTES:
        raise ValueError("policy file exceeds its size limit")
    try:
        decoded = json.loads(raw.decode("utf-8", "strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("policy file is malformed") from exc
    if not isinstance(decoded, dict):
        raise ValueError("policy file must contain an object")
    return decoded


def _write_private_json(directory: Path, filename: str, value: dict[str, Any]) -> None:
    encoded = (_canonical_json(value) + "\n").encode("utf-8", "strict")
    if len(encoded) > _MAX_POLICY_BYTES:
        raise ValueError("policy file exceeds its size limit")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".evidence-learning-", dir=directory
    )
    temporary = Path(temporary_name)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / filename)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_policy(value: Any) -> dict[str, Any]:
    required = {
        "schema_version",
        "catalog_version",
        "repository",
        "match_title_term_sha256",
        "prefetch_paths",
        "training_input_sha256",
        "holdout_input_sha256",
        "control_input_sha256",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("policy schema is invalid")
    if (
        type(value.get("schema_version")) is not int
        or value["schema_version"] != POLICY_SCHEMA_VERSION
        or type(value.get("catalog_version")) is not int
        or value["catalog_version"] != CATALOG_VERSION
        or _repository_name(value.get("repository")) is None
    ):
        raise ValueError("policy version or repository scope is invalid")
    terms = value.get("match_title_term_sha256")
    paths = value.get("prefetch_paths")
    if (
        not isinstance(terms, list)
        or not 1 <= len(terms) <= _MAX_MATCH_TERMS
        or terms != sorted(set(terms))
        or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in terms)
    ):
        raise ValueError("policy title matcher is invalid")
    if (
        not isinstance(paths, list)
        or len(paths) != _MAX_PATHS
        or any(
            not isinstance(path, str)
            or not sources._safe_relative_path(path)
            or sources._is_sensitive_path(path)
            for path in paths
        )
        or len(set(paths)) != len(paths)
    ):
        raise ValueError("policy source paths are invalid")
    for key in (
        "training_input_sha256",
        "holdout_input_sha256",
        "control_input_sha256",
    ):
        identities = value.get(key)
        if (
            not isinstance(identities, list)
            or not identities
            or identities != sorted(set(identities))
            or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in identities)
        ):
            raise ValueError("policy evaluation identities are invalid")
    if len(value["training_input_sha256"]) < 2 or len(value["holdout_input_sha256"]) < 2 or len(value["control_input_sha256"]) < 2:
        raise ValueError("policy has too few independent replay inputs")
    all_inputs = [
        *value["training_input_sha256"],
        *value["holdout_input_sha256"],
        *value["control_input_sha256"],
    ]
    if len(set(all_inputs)) != len(all_inputs):
        raise ValueError("policy replay input identities overlap")
    return value


def _active_policy(directory: Path, repo_root: Path) -> tuple[dict[str, Any], str] | None:
    if not directory.exists():
        return None
    safe_dir = _private_directory(directory, repo_root=repo_root)
    record = _read_private_json(safe_dir, _POLICY_FILENAME)
    if record is None:
        return None
    if set(record) != {
        "schema_version",
        "enabled",
        "policy",
        "policy_sha256",
        "proposed_by",
        "approved_by",
        "approval",
    }:
        return None
    if (
        type(record.get("schema_version")) is not int
        or record["schema_version"] != POLICY_SCHEMA_VERSION
        or record.get("enabled") is not True
    ):
        return None
    policy = _validate_policy(record.get("policy"))
    proposer = _operator_name(record.get("proposed_by"))
    approver = _operator_name(record.get("approved_by"))
    if proposer.casefold() == approver.casefold():
        return None
    digest = _digest(policy)
    approval = record.get("approval")
    if (
        record.get("policy_sha256") != digest
        or not isinstance(approval, dict)
        or set(approval) != {"approved_by", "policy_sha256"}
        or approval.get("approved_by") != approver
        or approval.get("policy_sha256") != digest
    ):
        return None
    return policy, digest


def _prefetch_context(
    repo: Repository,
    run_id: str,
    issue: dict[str, Any] | None,
    artifact: dict[str, Any],
    initial_sources: list[dict[str, Any]],
    source_catalog: list[dict[str, Any]],
    policy: dict[str, Any],
    policy_sha256: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Apply a single policy path using only IDs from this exact live catalog."""
    from . import workflow

    origin = sources._github_origin(repo)
    if (
        not isinstance(issue, dict)
        or issue.get("source_kind") != "github_read_only"
        or _repository_name(issue.get("repository")) != policy["repository"]
        or origin is None
        or policy["repository"].casefold() != f"{origin[0]}/{origin[1]}".casefold()
    ):
        return initial_sources, None, []
    if not set(policy["match_title_term_sha256"]).issubset(_issue_title_terms(issue)):
        return initial_sources, None, []
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        return initial_sources, None, []
    if not _OID_RE.fullmatch(artifact.get("revision", "")):
        return initial_sources, None, []
    metadata = workflow._analysis_file_metadata(artifact)
    catalog_by_path: dict[str, dict[str, Any]] = {}
    for item in source_catalog:
        if not isinstance(item, dict):
            return initial_sources, None, []
        path, identifier = item.get("path"), item.get("id")
        pinned = metadata.get(path) if isinstance(path, str) else None
        if (
            not isinstance(path, str)
            or not _EVIDENCE_ID_RE.fullmatch(identifier or "")
            or pinned is None
            or item.get("blob") != pinned["blob"]
            or item.get("size") != pinned["size"]
            or path in catalog_by_path
        ):
            return initial_sources, None, []
        catalog_by_path[path] = item
    target_path = policy["prefetch_paths"][0]
    target = catalog_by_path.get(target_path)
    if target is None:
        return initial_sources, None, []
    old_full: dict[str, dict[str, Any]] = {}
    initial_paths: list[str] = []
    for item in initial_sources:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or item["path"] in initial_paths
        ):
            return initial_sources, None, []
        initial_paths.append(item["path"])
        if isinstance(item.get("content"), str):
            old_full[item["path"]] = item
    if target_path in old_full:
        return initial_sources, None, []

    preferred = [*old_full]
    preferred.append(target_path)
    preferred.extend(path for path in initial_paths if path != target_path and path not in preferred)
    try:
        updated = workflow._source_context(
            repo,
            artifact["revision"],
            artifact,
            issue,
            preferred_paths=preferred,
        )
    except Exception:
        return initial_sources, None, []
    if (
        len(updated) > workflow.MAX_CONTEXT_FILES
        or len(workflow._json_text(updated).encode("utf-8", "strict"))
        > workflow.MAX_SOURCE_CONTEXT_JSON_BYTES
    ):
        return initial_sources, None, []
    updated_by_path = {item.get("path"): item for item in updated}
    if not isinstance(updated_by_path.get(target_path, {}).get("content"), str):
        return initial_sources, None, []
    for path, original in old_full.items():
        replacement = updated_by_path.get(path)
        if (
            not isinstance(replacement, dict)
            or replacement.get("blob") != original.get("blob")
            or replacement.get("size") != original.get("size")
            or replacement.get("content") != original.get("content")
        ):
            return initial_sources, None, []
    new_full_paths = {
        path
        for path, item in updated_by_path.items()
        if isinstance(item, dict) and isinstance(item.get("content"), str)
    } - set(old_full)
    if new_full_paths != {target_path}:
        return initial_sources, None, []

    displaced_omissions = [
        dict(item)
        for item in initial_sources
        if item.get("content") is None and item.get("path") not in updated_by_path
    ]
    bounded_context = {
        "pinned_source_files": updated,
        "prefetch_displaced_source_files": displaced_omissions,
    }
    if len(workflow._json_text(bounded_context).encode("utf-8", "strict")) > workflow.MAX_SOURCE_CONTEXT_JSON_BYTES:
        return initial_sources, None, []
    info = {
        "catalog_version": CATALOG_VERSION,
        "policy_sha256": policy_sha256,
        "included_source_evidence": [
            {
                "id": target["id"],
                "path": target["path"],
                "blob": target["blob"],
                "size": target["size"],
            }
        ],
    }
    return updated, info, displaced_omissions


def prefetch_review_sources(
    repo: Repository,
    run_id: str,
    issue: dict[str, Any] | None,
    artifact: dict[str, Any],
    initial_sources: list[dict[str, Any]],
    source_catalog: list[dict[str, Any]],
    *,
    policy_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Read an independently approved private policy and fail closed on errors."""
    try:
        directory = DEFAULT_POLICY_DIR if policy_dir is None else policy_dir
        loaded = _active_policy(directory, repo.root)
        if loaded is None:
            return initial_sources, None, []
        policy, digest = loaded
        return _prefetch_context(
            repo,
            run_id,
            issue,
            artifact,
            initial_sources,
            source_catalog,
            policy,
            digest,
        )
    except Exception:
        return initial_sources, None, []


def make_application_audit(
    run_id: str,
    attempt: int,
    pinned_revision: str,
    prefetch: dict[str, Any],
    original_catalog: list[dict[str, Any]],
    displaced_omissions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project only bounded identifiers and pinned metadata into the review audit."""
    target_rows = prefetch.get("included_source_evidence")
    if not isinstance(target_rows, list) or len(target_rows) != 1:
        raise ValueError("prefetch target metadata is invalid")
    target = target_rows[0]
    original = next(
        (
            item
            for item in original_catalog
            if isinstance(item, dict) and item.get("id") == target.get("id")
        ),
        None,
    )
    if original is None or any(
        original.get(key) != target.get(key) for key in ("id", "path", "blob", "size")
    ):
        raise ValueError("prefetch target was not in the original pinned catalog")
    catalog_by_path = {
        item.get("path"): item for item in original_catalog if isinstance(item, dict)
    }
    omitted: list[dict[str, Any]] = []
    for item in displaced_omissions:
        source = catalog_by_path.get(item.get("path")) if isinstance(item, dict) else None
        if source is None or source.get("blob") != item.get("blob"):
            raise ValueError("displaced omission is not in the original pinned catalog")
        omitted.append({key: source[key] for key in ("id", "path", "blob", "size")})
    return {
        "schema_version": POLICY_SCHEMA_VERSION,
        "catalog_version": CATALOG_VERSION,
        "policy_sha256": prefetch.get("policy_sha256"),
        "run_id": run_id,
        "attempt": attempt,
        "pinned_revision": pinned_revision,
        "original_evidence": {key: original[key] for key in ("id", "path", "blob", "size")},
        "current_evidence": {key: target[key] for key in ("id", "path", "blob", "size")},
        "omitted_metadata_evidence": sorted(omitted, key=lambda row: (row["id"], row["path"])),
    }


@dataclass
class _Observation:
    input_sha256: str
    repository: str
    issue: dict[str, Any]
    title_terms: set[str]
    state: dict[str, Any]
    artifact: dict[str, Any]
    initial_sources: list[dict[str, Any]]
    catalog: list[dict[str, Any]]
    included_paths: set[str]
    run_id: str


def _audit_record_from_state(state: dict[str, Any]) -> dict[str, Any] | None:
    review = state.get("reviews", {}).get("analyze")
    if not isinstance(review, dict):
        return None
    audit = review.get("evidence_retry")
    if not isinstance(audit, dict) or set(audit) != {
        "initial",
        "issued_ids",
        "requested_ids",
        "included_ids",
        "retry_status",
        "final",
    }:
        return None
    markers = [
        item
        for item in review.get("evidence", [])
        if isinstance(item, str) and item.startswith(_AUDIT_PREFIX)
    ]
    ledger_markers = [
        item
        for record in state.get("evidence", [])
        if isinstance(record, dict) and record.get("stage") == "analyze"
        for item in record.get("items", [])
        if isinstance(item, str) and item.startswith(_AUDIT_PREFIX)
    ]
    if len(markers) != 1 or len(ledger_markers) != 1 or markers != ledger_markers:
        return None
    try:
        persisted = json.loads(markers[0][len(_AUDIT_PREFIX) :])
    except json.JSONDecodeError:
        return None
    return audit if persisted == audit else None


def _review_projection_valid(value: Any, verdict: str, reason: str) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"verdict", "reason_code", "session_sha256", "evidence_sha256"}
        and value.get("verdict") == verdict
        and value.get("reason_code") == reason
        and isinstance(value.get("session_sha256"), str)
        and _SHA256_RE.fullmatch(value["session_sha256"]) is not None
        and isinstance(value.get("evidence_sha256"), str)
        and _SHA256_RE.fullmatch(value["evidence_sha256"]) is not None
    )


def _base_observation(
    repo: Repository,
    run_id: str,
    state: dict[str, Any],
    *,
    previous_ranking: bool = False,
) -> _Observation | None:
    from . import workflow

    issue = state.get("issue")
    repository = _repository_name(issue.get("repository")) if isinstance(issue, dict) else None
    origin = sources._github_origin(repo)
    if (
        state.get("schema_version") != 1
        or "self_host_scope" in state
        or repository is None
        or not isinstance(issue, dict)
        or not isinstance(issue.get("title"), str)
        or issue.get("source_kind") != "github_read_only"
        or origin is None
        or repository.casefold() != f"{origin[0]}/{origin[1]}".casefold()
    ):
        return None
    stage = state.get("stages", {}).get("analyze")
    history = stage.get("history") if isinstance(stage, dict) else None
    if (
        not isinstance(stage, dict)
        or stage.get("status") != "passed"
        or stage.get("attempts") != 1
        or not isinstance(history, list)
        or len(history) != 1
        or not isinstance(history[0], dict)
        or history[0].get("status") != "passed"
        or history[0].get("attempt") != 1
        or not isinstance(history[0].get("artifact_sha256"), str)
        or not _SHA256_RE.fullmatch(history[0]["artifact_sha256"])
        or not isinstance(history[0].get("review_sha256"), str)
        or not _SHA256_RE.fullmatch(history[0]["review_sha256"])
        or not isinstance(history[0].get("artifact_stable_sha256"), str)
        or not _SHA256_RE.fullmatch(history[0]["artifact_stable_sha256"])
    ):
        return None
    review = state.get("reviews", {}).get("analyze")
    if (
        not isinstance(review, dict)
        or review.get("verdict") != "PASS"
        or review.get("reviewer_verdict") != "PASS"
        or review.get("checks_verdict") != "PASS"
        or review.get("stop_source") != "none"
        or review.get("reason_code") != "none"
        or not isinstance(review.get("checks"), list)
        or any(not isinstance(item, dict) or item.get("passed") is not True for item in review["checks"])
        or history[0].get("reviewer_verdict") != "PASS"
        or history[0].get("checks_verdict") != "PASS"
        or history[0].get("stop_source") != "none"
        or history[0].get("reason_code") != "none"
        or history[0].get("feedback_ids") != []
        or history[0].get("failed_check_ids") != []
    ):
        return None
    artifact = stage.get("artifact")
    revision = state.get("revision")
    try:
        workflow._validate_analysis_review_artifact(artifact, revision)
        if (
            history[0]["artifact_sha256"] != _state_digest(artifact)
            or history[0]["review_sha256"] != _state_digest(review)
            or state.get("issue_sha256") != _state_digest(issue)
        ):
            return None
        initial_sources = workflow._source_context(
            repo, revision, artifact, issue, previous_ranking=previous_ranking
        )
        catalog = workflow._available_source_evidence(run_id, 1, artifact, initial_sources)
    except Exception:
        return None
    input_sha256 = _digest(
        {
            "repository": repository,
            "revision": revision,
            "issue_sha256": state.get("issue_sha256"),
            "artifact_sha256": history[0].get("artifact_sha256"),
        }
    )
    return _Observation(
        input_sha256=input_sha256,
        repository=repository,
        issue=issue,
        title_terms=_issue_title_terms(issue),
        state=state,
        artifact=artifact,
        initial_sources=initial_sources,
        catalog=catalog,
        included_paths=set(),
        run_id=run_id,
    )


def _positive_observation(repo: Repository, run_id: str, state: dict[str, Any]) -> _Observation | None:
    observation = _base_observation(repo, run_id, state)
    previous_only = observation is None
    if previous_only:
        observation = _base_observation(repo, run_id, state, previous_ranking=True)
    issue = state.get("issue")
    if observation is None or not isinstance(issue, dict):
        return None
    if _has_prefetch_application(state):
        return None
    audit = _audit_record_from_state(state)
    review = state["reviews"]["analyze"]
    if (
        audit is None
        or review.get("evidence_retry") != audit
        or not _review_projection_valid(audit.get("initial"), "BLOCK", "insufficient_context")
        or not _review_projection_valid(audit.get("final"), "PASS", "none")
        or audit["initial"]["session_sha256"] == audit["final"]["session_sha256"]
        or audit.get("retry_status") != "reviewed"
        or review.get("session_id") is None
        or hashlib.sha256(review["session_id"].encode("utf-8", "strict")).hexdigest()
        != audit["final"].get("session_sha256")
        or not any(
            item == "prior_reviewer_session_sha256:" + audit["initial"]["session_sha256"]
            for item in review.get("evidence", [])
        )
    ):
        return None
    if not previous_only:
        replayed = _replay_positive(repo, run_id, state, audit, observation, previous_ranking=False)
        if replayed is not None:
            return replayed
        # The run may have been recorded with the earlier source ranking.
        observation = _base_observation(repo, run_id, state, previous_ranking=True)
        if observation is None:
            return None
    return _replay_positive(repo, run_id, state, audit, observation, previous_ranking=True)


def _replay_positive(
    repo: Repository,
    run_id: str,
    state: dict[str, Any],
    audit: dict[str, Any],
    observation: _Observation,
    *,
    previous_ranking: bool,
) -> _Observation | None:
    """Check one reconstruction of the run against its recorded evidence audit."""
    from . import workflow

    issued = audit.get("issued_ids")
    requested = audit.get("requested_ids")
    included = audit.get("included_ids")
    catalog_by_id = {
        item.get("id"): item for item in observation.catalog if isinstance(item, dict)
    }
    if (
        not isinstance(issued, list)
        or not issued
        or issued != [item.get("id") for item in observation.catalog]
        or len(issued) != len(set(issued))
        or any(not isinstance(item, str) or not _EVIDENCE_ID_RE.fullmatch(item) for item in issued)
        or not isinstance(requested, list)
        or not requested
        or len(requested) != len(set(requested))
        or any(item not in catalog_by_id for item in requested)
        or not isinstance(included, list)
        or not included
        or len(included) != len(set(included))
        or any(item not in requested for item in included)
    ):
        return None
    requested_paths = [catalog_by_id[item]["path"] for item in requested]
    try:
        replay = object.__new__(workflow.Factory)
        replay.repo = repo
        replay._self_host_grant = None
        retry_sources, _displaced, _omitted = workflow.Factory._analysis_retry_source_view(
            replay,
            observation.artifact,
            state,
            run_id,
            observation.initial_sources,
            requested_paths,
            previous_ranking=previous_ranking,
        )
    except Exception:
        return None
    retry_by_path = {item.get("path"): item for item in retry_sources or []}
    reconstructed_included = [
        identifier
        for identifier, path in zip(requested, requested_paths)
        if isinstance(retry_by_path.get(path, {}).get("content"), str)
    ]
    if reconstructed_included != included:
        return None
    observation.included_paths = {
        catalog_by_id[identifier]["path"] for identifier in included
    }
    return observation


def _control_observation(repo: Repository, run_id: str, state: dict[str, Any]) -> _Observation | None:
    observation = _base_observation(repo, run_id, state)
    if observation is None:
        return None
    issue = observation.issue
    if _audit_record_from_state(state) is not None or _has_prefetch_application(state):
        return None
    if any(
        isinstance(item, dict)
        and item.get("stage") == "analyze"
        and any(isinstance(value, str) and value.startswith(_AUDIT_PREFIX) for value in item.get("items", []))
        for item in state.get("evidence", [])
    ):
        return None
    if not isinstance(issue.get("number"), int):
        return None
    return observation


def _has_prefetch_application(state: dict[str, Any]) -> bool:
    review = state.get("reviews", {}).get("analyze")
    if isinstance(review, dict) and "learned_prefetch_audit" in review:
        return True
    evidence = review.get("evidence", []) if isinstance(review, dict) else []
    return any(
        isinstance(item, str) and item.startswith(_PREFETCH_AUDIT_PREFIX)
        for item in evidence
    ) or any(
        isinstance(record, dict)
        and record.get("stage") == "analyze"
        and any(
            isinstance(item, str) and item.startswith(_PREFETCH_AUDIT_PREFIX)
            for item in record.get("items", [])
        )
        for record in state.get("evidence", [])
    )


def _collect_observations(repo: Repository) -> tuple[list[_Observation], list[_Observation]]:
    store = Store(repo.state_dir)
    runs_dir = store.runs_dir
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return [], []
    positives: dict[str, _Observation] = {}
    controls: dict[str, _Observation] = {}
    try:
        entries = sorted(runs_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return [], []
    for entry in entries:
        run_id = entry.name
        if not _RUN_ID_RE.fullmatch(run_id):
            continue
        try:
            state = store.load(run_id)
        except (StateError, OSError, ValueError):
            continue
        positive = _positive_observation(repo, run_id, state)
        if positive is not None:
            positives.setdefault(positive.input_sha256, positive)
            continue
        control = _control_observation(repo, run_id, state)
        if control is not None:
            controls.setdefault(control.input_sha256, control)
    return list(positives.values()), list(controls.values())


def _evaluate_candidate(
    repo: Repository,
    positives: list[_Observation],
    controls: list[_Observation],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    positives = sorted(positives, key=lambda item: item.input_sha256)
    controls = sorted(controls, key=lambda item: item.input_sha256)
    report: dict[str, Any] = {
        "eligible": False,
        "positive_input_count": len(positives),
        "control_input_count": len(controls),
        "heldout_true_positive_count": 0,
        "controls_without_match_count": 0,
        "reason": "insufficient_independent_inputs",
    }
    if len(positives) < 4 or len(controls) < 2:
        return None, report
    repositories = {item.repository for item in positives}
    if len(repositories) != 1 or any(item.repository not in repositories for item in controls):
        report["reason"] = "repository_scope_mismatch"
        return None, report
    holdout_count = max(2, len(positives) // 4)
    if len(positives) - holdout_count < 2:
        return None, report
    training = positives[:-holdout_count]
    holdout = positives[-holdout_count:]
    common_terms = set.intersection(*(item.title_terms for item in training))
    match_terms = sorted(common_terms)[:_MAX_MATCH_TERMS]
    if not match_terms:
        report["reason"] = "no_training_title_match"
        return None, report
    common_paths = set.intersection(*(item.included_paths for item in training))
    if not common_paths:
        report["reason"] = "no_common_successfully_added_source"
        return None, report
    target_path = min(
        common_paths,
        key=lambda path: (
            sum(
                next(item["size"] for item in positive.catalog if item.get("path") == path)
                for positive in training
            ),
            path,
        ),
    )
    policy = _validate_policy(
        {
            "schema_version": POLICY_SCHEMA_VERSION,
            "catalog_version": CATALOG_VERSION,
            "repository": next(iter(repositories)),
            "match_title_term_sha256": match_terms,
            "prefetch_paths": [target_path],
            "training_input_sha256": sorted(item.input_sha256 for item in training),
            "holdout_input_sha256": sorted(item.input_sha256 for item in holdout),
            "control_input_sha256": sorted(item.input_sha256 for item in controls),
        }
    )
    policy_sha256 = _digest(policy)
    for observation in holdout:
        if target_path not in observation.included_paths:
            report["reason"] = "heldout_path_not_in_original_audit"
            return None, report
        updated, audit, _displaced = _prefetch_context(
            repo,
            observation.run_id,
            observation.issue,
            observation.artifact,
            observation.initial_sources,
            observation.catalog,
            policy,
            policy_sha256,
        )
        included = [item for item in updated if item.get("path") == target_path and isinstance(item.get("content"), str)]
        if audit is None or len(included) != 1:
            report["reason"] = "heldout_prefetch_not_added"
            return None, report
        if len(updated) > 8:
            report["reason"] = "heldout_file_limit_regression"
            return None, report
    report["heldout_true_positive_count"] = len(holdout)
    for observation in controls:
        if observation.repository != policy["repository"]:
            report["reason"] = "control_repository_mismatch"
            return None, report
        if set(match_terms).issubset(observation.title_terms):
            report["reason"] = "control_matched_training_policy"
            return None, report
        updated, audit, displaced = _prefetch_context(
            repo,
            observation.run_id,
            observation.issue,
            observation.artifact,
            observation.initial_sources,
            observation.catalog,
            policy,
            policy_sha256,
        )
        if audit is not None or displaced or updated != observation.initial_sources:
            report["reason"] = "control_payload_changed"
            return None, report
    report.update(
        {
            "eligible": True,
            "controls_without_match_count": len(controls),
            "reason": "heldout_and_controls_passed",
        }
    )
    report["training_input_sha256"] = policy["training_input_sha256"]
    report["holdout_input_sha256"] = policy["holdout_input_sha256"]
    report["control_input_sha256"] = policy["control_input_sha256"]
    return policy, report


def _collect_and_evaluate(repo: Repository) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    positives, controls = _collect_observations(repo)
    return _evaluate_candidate(repo, positives, controls)


def _proposal_replay(report: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "eligible",
        "positive_input_count",
        "control_input_count",
        "heldout_true_positive_count",
        "controls_without_match_count",
        "reason",
        "training_input_sha256",
        "holdout_input_sha256",
        "control_input_sha256",
    )
    return {key: report.get(key) for key in fields}


def _history(directory: Path) -> dict[str, Any]:
    history = _read_private_json(directory, _HISTORY_FILENAME)
    if history is None:
        return {"schema_version": POLICY_SCHEMA_VERSION, "events": []}
    if (
        set(history) != {"schema_version", "events"}
        or type(history.get("schema_version")) is not int
        or history["schema_version"] != POLICY_SCHEMA_VERSION
        or not isinstance(history.get("events"), list)
        or len(history["events"]) > _HISTORY_LIMIT
    ):
        raise ValueError("operator policy history is invalid")
    event_ids: set[str] = set()
    for event in history["events"]:
        if not isinstance(event, dict) or event.get("kind") not in {"approved", "disabled"}:
            raise ValueError("operator policy history event is invalid")
        common = {"event_id", "kind", "policy_sha256", "repository"}
        if (
            not isinstance(event.get("event_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", event["event_id"])
            or not _SHA256_RE.fullmatch(event.get("policy_sha256", ""))
            or _repository_name(event.get("repository")) is None
        ):
            raise ValueError("operator policy history scope is invalid")
        if event["event_id"] in event_ids:
            raise ValueError("operator policy history contains duplicate event IDs")
        event_ids.add(event["event_id"])
        if event["kind"] == "approved":
            required = common | {"proposed_by", "approved_by", "source_repo_path"}
            if set(event) != required:
                raise ValueError("operator policy approval history is invalid")
            _operator_name(event["proposed_by"])
            _operator_name(event["approved_by"])
            if event["proposed_by"].casefold() == event["approved_by"].casefold():
                raise ValueError("operator policy approval history is not independent")
            if (
                not isinstance(event["source_repo_path"], str)
                or len(event["source_repo_path"]) > 2_048
                or not Path(event["source_repo_path"]).is_absolute()
            ):
                raise ValueError("operator policy history repository path is invalid")
        else:
            required = common | {"operator", "reason"}
            if set(event) != required:
                raise ValueError("operator policy disable history is invalid")
            _operator_name(event["operator"])
            reason = event["reason"]
            if (
                not isinstance(reason, str)
                or not reason
                or len(reason) > 240
                or any(ord(char) < 32 for char in reason)
            ):
                raise ValueError("operator policy disable history reason is invalid")
    return history


def _record_history(directory: Path, event: dict[str, Any]) -> None:
    history = _history(directory)
    events = history["events"]
    events.append(event)
    history["events"] = events[-_HISTORY_LIMIT:]
    _write_private_json(directory, _HISTORY_FILENAME, history)


def _valid_disabled_record(record: dict[str, Any]) -> bool:
    try:
        if set(record) != {
            "schema_version",
            "enabled",
            "policy",
            "policy_sha256",
            "proposed_by",
            "approved_by",
            "approval",
            "disable",
        } or record.get("enabled") is not False:
            return False
        policy = _validate_policy(record["policy"])
        digest = _digest(policy)
        proposer, approver = _operator_name(record["proposed_by"]), _operator_name(
            record["approved_by"]
        )
        approval, disabled = record["approval"], record["disable"]
        if (
            type(record.get("schema_version")) is not int
            or record.get("schema_version") != POLICY_SCHEMA_VERSION
            or record.get("policy_sha256") != digest
            or proposer.casefold() == approver.casefold()
            or not isinstance(approval, dict)
            or set(approval) != {"approved_by", "policy_sha256"}
            or approval != {"approved_by": approver, "policy_sha256": digest}
            or not isinstance(disabled, dict)
            or set(disabled) != {"by", "reason"}
        ):
            return False
        _operator_name(disabled["by"])
        reason = disabled["reason"]
        return (
            isinstance(reason, str)
            and bool(reason)
            and len(reason) <= 240
            and not any(ord(char) < 32 for char in reason)
        )
    except (ValueError, TypeError, KeyError):
        return False


def _command_propose(args: argparse.Namespace) -> dict[str, Any]:
    repo = Repository(args.repo)
    directory = _private_directory(
        args.policy_dir or DEFAULT_POLICY_DIR,
        create=True,
        repo_root=repo.root,
    )
    if (directory / _PROPOSAL_FILENAME).exists():
        raise ValueError("a proposal already exists; inspect or remove it before proposing again")
    active = _read_private_json(directory, _POLICY_FILENAME)
    if active is not None and (
        active.get("enabled") is True or not _valid_disabled_record(active)
    ):
        raise ValueError("an active or invalid policy record already exists")
    policy, report = _collect_and_evaluate(repo)
    if policy is None:
        return {"status": "not_eligible", "report": report}
    proposer = _operator_name(args.proposer)
    policy_sha256 = _digest(policy)
    origin = sources._github_origin(repo)
    if origin is None or policy["repository"].casefold() != f"{origin[0]}/{origin[1]}".casefold():
        raise ValueError("candidate repository origin does not match replayed policy scope")
    proposal = {
        "schema_version": POLICY_SCHEMA_VERSION,
        "policy": policy,
        "policy_sha256": policy_sha256,
        "proposed_by": proposer,
        "source_repo_path": str(repo.root.resolve(strict=True)),
        "source_origin_repository": f"{origin[0]}/{origin[1]}",
        "replay": _proposal_replay(report),
    }
    _write_private_json(directory, _PROPOSAL_FILENAME, proposal)
    return {
        "status": "proposed",
        "policy_sha256": policy_sha256,
        "source_repo_path": proposal["source_repo_path"],
        "source_origin_repository": proposal["source_origin_repository"],
        "report": report,
    }


def _command_approve(args: argparse.Namespace) -> dict[str, Any]:
    repo = Repository(args.repo)
    directory = _private_directory(
        args.policy_dir or DEFAULT_POLICY_DIR,
        create=False,
        repo_root=repo.root,
    )
    proposal = _read_private_json(directory, _PROPOSAL_FILENAME)
    if proposal is None or set(proposal) != {
        "schema_version",
        "policy",
        "policy_sha256",
        "proposed_by",
        "source_repo_path",
        "source_origin_repository",
        "replay",
    }:
        raise ValueError("no valid policy proposal is available")
    if proposal.get("schema_version") != POLICY_SCHEMA_VERSION:
        raise ValueError("proposal version is unsupported")
    policy = _validate_policy(proposal.get("policy"))
    proposer = _operator_name(proposal.get("proposed_by"))
    approver = _operator_name(args.approver)
    digest = _digest(policy)
    root = str(repo.root.resolve(strict=True))
    origin = sources._github_origin(repo)
    current_policy, current_report = _collect_and_evaluate(repo)
    current_replay = _proposal_replay(current_report)
    if (
        proposal.get("policy_sha256") != digest
        or args.policy_sha256 != digest
        or proposal.get("source_repo_path") != root
        or origin is None
        or proposal.get("source_origin_repository") != f"{origin[0]}/{origin[1]}"
        or policy["repository"].casefold() != f"{origin[0]}/{origin[1]}".casefold()
        or args.repository is None
        or args.repository.casefold() != f"{origin[0]}/{origin[1]}".casefold()
        or current_policy != policy
        or current_report.get("eligible") is not True
        or proposal.get("replay") != current_replay
    ):
        raise ValueError("proposal is stale, forged, or bound to a different repository")
    if proposer.casefold() == approver.casefold():
        raise ValueError("policy proposer and approver must be independent operators")
    previous = _read_private_json(directory, _POLICY_FILENAME)
    if previous is not None and not _valid_disabled_record(previous):
        raise ValueError("an active or invalid policy record already exists")
    active = {
        "schema_version": POLICY_SCHEMA_VERSION,
        "enabled": True,
        "policy": policy,
        "policy_sha256": digest,
        "proposed_by": proposer,
        "approved_by": approver,
        "approval": {"approved_by": approver, "policy_sha256": digest},
    }
    _record_history(
        directory,
        {
            "event_id": uuid.uuid4().hex,
            "kind": "approved",
            "policy_sha256": digest,
            "repository": policy["repository"],
            "proposed_by": proposer,
            "approved_by": approver,
            "source_repo_path": root,
        },
    )
    _write_private_json(directory, _POLICY_FILENAME, active)
    (directory / _PROPOSAL_FILENAME).unlink(missing_ok=True)
    return {"status": "approved", "policy_sha256": digest}


def _command_disable(args: argparse.Namespace) -> dict[str, Any]:
    repo = Repository(args.repo)
    directory = _private_directory(
        args.policy_dir or DEFAULT_POLICY_DIR,
        create=False,
        repo_root=repo.root,
    )
    active = _read_private_json(directory, _POLICY_FILENAME)
    if active is None:
        return {"status": "already_disabled"}
    if active.get("enabled") is False:
        if not _valid_disabled_record(active):
            raise ValueError("disabled policy record is invalid")
        return {"status": "already_disabled", "policy_sha256": active["policy_sha256"]}
    if _active_policy(directory, repo.root) is None:
        raise ValueError("active policy record is invalid")
    operator = _operator_name(args.operator)
    reason = args.reason.strip()
    if not reason or len(reason) > 240 or any(ord(char) < 32 for char in reason):
        raise ValueError("disable reason is invalid")
    active["enabled"] = False
    active["disable"] = {"by": operator, "reason": reason}
    _write_private_json(directory, _POLICY_FILENAME, active)
    _record_history(
        directory,
        {
            "event_id": uuid.uuid4().hex,
            "kind": "disabled",
            "policy_sha256": active["policy_sha256"],
            "repository": active["policy"]["repository"],
            "operator": operator,
            "reason": reason,
        },
    )
    return {"status": "disabled", "policy_sha256": active["policy_sha256"]}


def _command_status(args: argparse.Namespace) -> dict[str, Any]:
    directory = _private_directory(args.policy_dir or DEFAULT_POLICY_DIR)
    try:
        active = _read_private_json(directory, _POLICY_FILENAME)
    except (FileNotFoundError, ValueError, OSError):
        return {"status": "disabled"}
    if active is None or active.get("enabled") is not True:
        return {"status": "disabled"}
    try:
        policy = _validate_policy(active.get("policy"))
        digest = _digest(policy)
        proposer = _operator_name(active.get("proposed_by"))
        approver = _operator_name(active.get("approved_by"))
        approval = active.get("approval")
        valid = (
            active.get("policy_sha256") == digest
            and proposer.casefold() != approver.casefold()
            and isinstance(approval, dict)
            and approval.get("policy_sha256") == digest
            and approval.get("approved_by") == approver
        )
    except (ValueError, TypeError):
        valid = False
        digest = None
    return {"status": "enabled" if valid else "disabled", "policy_sha256": digest if valid else None}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m factory.evidence_learning")
    sub = parser.add_subparsers(dest="command", required=True)
    propose = sub.add_parser("propose", help="replay validated local run evidence and save an inactive proposal")
    propose.add_argument("--repo", required=True)
    propose.add_argument("--policy-dir", type=Path)
    propose.add_argument("--proposer", required=True)
    approve = sub.add_parser("approve", help="approve one exact proposal digest as an independent operator")
    approve.add_argument("--repo", required=True)
    approve.add_argument("--policy-dir", type=Path)
    approve.add_argument("--approver", required=True)
    approve.add_argument("--policy-sha256", required=True)
    approve.add_argument("--repository")
    disable = sub.add_parser("disable", help="disable the currently approved policy")
    disable.add_argument("--repo", required=True)
    disable.add_argument("--policy-dir", type=Path)
    disable.add_argument("--operator", required=True)
    disable.add_argument("--reason", required=True)
    status = sub.add_parser("status", help="show whether a private approved policy is active")
    status.add_argument("--policy-dir", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "propose":
            result = _command_propose(args)
        elif args.command == "approve":
            result = _command_approve(args)
        elif args.command == "disable":
            result = _command_disable(args)
        elif args.command == "status":
            result = _command_status(args)
        else:
            raise ValueError("unsupported evidence-learning operation")
    except Exception as exc:
        result = {"status": "error", "reason": type(exc).__name__}
        print(json.dumps(result, sort_keys=True))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    from factory import check_python

    check_python()
    raise SystemExit(main())
