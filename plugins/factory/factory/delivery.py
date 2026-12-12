"""Local delivery evidence, operator holdouts, and offline handoff plans.

Receipts are portable integrity records, not signatures or attestations.  The
optional provider adapter below only records a local lifecycle; it never calls
an external service or starts a deployment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from . import preview, sources
from .state import StateError, Store


RECEIPT_VERSION = 1
SCENARIO_VERSION = 1
MAX_RECEIPT_BYTES = 1_048_576
MAX_SCENARIO_BYTES = 4_194_304
MAX_SCENARIO_FILES = 128
MAX_SCENARIO_CHECKS = 100
MAX_SCENARIO_FILE_BYTES = 1_048_576
MAX_PROVIDER_TTL_SECONDS = 86_400
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_RESERVED_RE = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$")
_SCENARIO_INTERPRETERS = {
    ".py": ("python3", "-I"),
    ".pyw": ("python3", "-I"),
    ".js": ("node",),
    ".mjs": ("node",),
    ".cjs": ("node",),
    ".sh": ("sh",),
    ".bash": ("bash",),
    ".rb": ("ruby",),
    ".pl": ("perl",),
    ".php": ("php",),
    ".lua": ("lua",),
}


class DeliveryError(ValueError):
    """Raised when local delivery evidence or a handoff input is invalid."""


def canonical_sha256(value: Any) -> str:
    try:
        raw = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise DeliveryError("Value cannot be represented as canonical JSON") from exc
    return hashlib.sha256(raw).hexdigest()


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise DeliveryError("JSON object contains a duplicate key")
        value[key] = item
    return value


def _checked_json(path: Path, limit: int, label: str) -> Any:
    if path.is_symlink():
        raise DeliveryError(f"{label} path must not be a symlink")
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_size > limit:
            raise DeliveryError(f"{label} file is not a bounded regular file")
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise DeliveryError(f"{label} file could not be read") from exc
    if len(raw) > limit:
        raise DeliveryError(f"{label} file exceeds the size limit")
    try:
        return json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_pairs_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise DeliveryError(f"{label} must be valid UTF-8 JSON") from exc


def _safe_component(name: str) -> bool:
    return bool(
        name
        and name not in {".", ".."}
        and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        and name.rstrip(" .") == name
        and not _RESERVED_RE.fullmatch(name)
    )


def _safe_scenario_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise DeliveryError("Scenario paths must be safe relative POSIX paths")
    path = PurePosixPath(value)
    if path.is_absolute() or value != path.as_posix() or any(not _safe_component(part) for part in path.parts):
        raise DeliveryError("Scenario paths must be safe relative POSIX paths")
    return value


def load_holdout_scenario(path: Path | str, repo_root: Path | str) -> dict[str, Any]:
    """Load a fixed operator scenario from outside the candidate repository."""
    try:
        scenario_input = Path(path).expanduser()
        root_input = Path(repo_root).expanduser()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DeliveryError("Operator scenario or target repository path is invalid") from exc
    try:
        if scenario_input.is_symlink():
            raise DeliveryError("Operator scenario path must not be a symlink")
        if root_input.is_symlink():
            raise DeliveryError("Target repository path must not be a symlink")
        scenario_path = scenario_input.resolve(strict=True)
        root = root_input.resolve(strict=True)
    except DeliveryError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise DeliveryError("Operator scenario or target repository is unavailable") from exc
    if not root.is_dir():
        raise DeliveryError("Target repository path must be a directory")
    try:
        common_dir = sources.Repository(root).state_dir.parent.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise DeliveryError("Git metadata path could not be checked safely") from exc
    try:
        scenario_path.relative_to(root)
    except ValueError:
        pass
    else:
        raise DeliveryError("Operator scenario must be outside the target repository")
    try:
        scenario_path.relative_to(common_dir)
    except ValueError:
        pass
    else:
        raise DeliveryError("Operator scenario must be outside Git metadata")
    raw = _checked_json(scenario_path, MAX_SCENARIO_BYTES, "Operator scenario")
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "files", "checks"}:
        raise DeliveryError("Operator scenario has an unsupported shape")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCENARIO_VERSION:
        raise DeliveryError("Operator scenario version is unsupported")
    files = raw.get("files")
    checks = raw.get("checks")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_SCENARIO_FILES:
        raise DeliveryError("Operator scenario must contain bounded test files")
    if not isinstance(checks, list) or not 1 <= len(checks) <= MAX_SCENARIO_CHECKS:
        raise DeliveryError("Operator scenario must contain bounded checks")
    normalized_files: list[dict[str, str]] = []
    file_by_path: dict[str, str] = {}
    seen: dict[str, str] = {}
    byte_count = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "content"}:
            raise DeliveryError("Operator scenario file entry is malformed")
        relative = _safe_scenario_path(item["path"])
        content = item["content"]
        if not isinstance(content, str):
            raise DeliveryError("Operator scenario file content must be text")
        try:
            encoded = content.encode("utf-8", "strict")
        except UnicodeEncodeError as exc:
            raise DeliveryError("Operator scenario file content is not UTF-8") from exc
        byte_count += len(encoded)
        if len(encoded) > MAX_SCENARIO_FILE_BYTES or byte_count > MAX_SCENARIO_BYTES:
            raise DeliveryError("Operator scenario files exceed the size limit")
        components = PurePosixPath(relative).parts
        for index in range(1, len(components) + 1):
            prefix = "/".join(components[:index])
            collision_key = unicodedata.normalize("NFC", prefix).casefold()
            previous = seen.get(collision_key)
            if previous is not None and previous != prefix:
                raise DeliveryError("Operator scenario contains a casefold or Unicode path collision")
            seen[collision_key] = prefix
        file_by_path[relative] = content
        normalized_files.append({"path": relative, "content": content})
    file_paths = set(file_by_path)
    if any(
        other.startswith(relative + "/")
        for relative in file_paths
        for other in file_paths
        if other != relative
    ):
        raise DeliveryError("Operator scenario file and directory paths collide")
    normalized_checks: list[dict[str, Any]] = []
    check_ids: set[str] = set()
    for item in checks:
        if not isinstance(item, dict) or set(item) - {"id", "category", "description", "file", "argv", "timeout_seconds"}:
            raise DeliveryError("Operator scenario check is malformed")
        if not {"id", "category", "description", "file", "argv"}.issubset(item):
            raise DeliveryError("Operator scenario check is missing required fields")
        identifier = item["id"]
        category = item["category"]
        description = item["description"]
        relative = _safe_scenario_path(item["file"])
        argv = item["argv"]
        timeout = item.get("timeout_seconds", 30)
        if (
            not isinstance(identifier, str)
            or not _CHECK_ID_RE.fullmatch(identifier)
            or identifier in check_ids
            or not isinstance(category, str)
            or category not in {"static", "acceptance", "red_team"}
            or not isinstance(description, str)
            or not isinstance(argv, list)
            or relative not in file_by_path
        ):
            raise DeliveryError("Operator scenario check identity is invalid")
        scenario_file = f"/factory-holdout/{relative}"
        if scenario_file not in argv:
            raise DeliveryError("Operator scenario command must execute its separately mounted test file")
        interpreter = _SCENARIO_INTERPRETERS.get(PurePosixPath(relative).suffix.casefold())
        if interpreter is None or argv[: len(interpreter)] != list(interpreter):
            raise DeliveryError("Operator scenario file has no supported isolated interpreter")
        if len(argv) <= len(interpreter) or argv[len(interpreter)] != scenario_file:
            raise DeliveryError("Operator scenario interpreter must execute its pinned file directly")
        if type(timeout) not in {int, float} or not 1 <= float(timeout) <= 120:
            raise DeliveryError("Operator scenario check timeout is invalid")
        # Reuse Factory's bounded argv, credential, and description checks.
        check = {
            "id": identifier,
            "category": category,
            "description": description,
            "argv": argv,
            "timeout_seconds": float(timeout),
        }
        try:
            checked = preview.normalize_recipe(
                {
                    "version": 1,
                    "image": "python:3.12-slim",
                    "argv": ["python3", "-I", "-m", "http.server", "8765", "--bind", "127.0.0.1", "--directory", "/workspace"],
                    "port": 8765,
                    "health_path": "/",
                    "checks": [check],
                }
            )["checks"][0]
        except preview.PreviewError as exc:
            raise DeliveryError("Operator scenario check is invalid") from exc
        check_ids.add(identifier)
        normalized_checks.append(
            {
                "id": checked["id"],
                "category": checked["category"],
                "description": checked["description"],
                "file": relative,
                "argv": checked["argv"],
                "timeout_seconds": checked["timeout_seconds"],
            }
        )
    normalized = {
        "schema_version": SCENARIO_VERSION,
        "files": sorted(normalized_files, key=lambda item: item["path"]),
        "checks": normalized_checks,
    }
    normalized["sha256"] = canonical_sha256(normalized)
    return normalized


@contextmanager
def materialize_holdout_scenario(scenario: dict[str, Any]) -> Iterator[Path]:
    """Materialize approved external bytes into a short-lived read-only mount."""
    if not isinstance(scenario, dict) or not _SHA256_RE.fullmatch(str(scenario.get("sha256", ""))):
        raise DeliveryError("Operator scenario identity is invalid")
    expected_digest = scenario["sha256"]
    unsigned = {key: value for key, value in scenario.items() if key != "sha256"}
    if canonical_sha256(unsigned) != expected_digest:
        raise DeliveryError("Operator scenario bytes differ from their pinned digest")
    with tempfile.TemporaryDirectory(prefix="factory-holdout-") as temporary:
        root = Path(temporary).resolve(strict=True)
        root.chmod(0o755)
        for item in scenario["files"]:
            relative = _safe_scenario_path(item["path"])
            destination = root.joinpath(*PurePosixPath(relative).parts)
            cursor = root
            for component in PurePosixPath(relative).parts[:-1]:
                cursor = cursor / component
                cursor.mkdir(mode=0o755, exist_ok=True)
                cursor.chmod(0o755)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(destination, flags, 0o444)
                os.fchmod(descriptor, 0o444)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(item["content"].encode("utf-8", "strict"))
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as exc:
                raise DeliveryError("Operator scenario could not be materialized safely") from exc
        yield root


def holdout_commands(scenario: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(scenario, dict) or not _SHA256_RE.fullmatch(str(scenario.get("sha256", ""))):
        raise DeliveryError("Operator scenario identity is invalid")
    return [
        {
            "id": item["id"],
            "category": item["category"],
            "description": item["description"],
            "argv": list(item["argv"]),
            "timeout_seconds": item["timeout_seconds"],
        }
        for item in scenario["checks"]
    ]


def _live_candidate(repo: sources.Repository, run_id: str) -> tuple[str, str, str]:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise DeliveryError("Run ID is invalid")
    ref = f"refs/heads/factory/{run_id}"
    try:
        result = sources.git_run(
            repo.root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{ref}^{{commit}}",
        )
        commit = result.stdout.decode("ascii", "strict").strip()
        if not _OID_RE.fullmatch(commit):
            raise DeliveryError("Approved candidate identity is invalid")
        tree_result = sources.git_run(repo.root, "rev-parse", "--verify", f"{commit}^{{tree}}")
        tree = tree_result.stdout.decode("ascii", "strict").strip()
    except (sources.SourceError, UnicodeDecodeError, OSError) as exc:
        raise DeliveryError("Approved candidate ref is unavailable") from exc
    if not _OID_RE.fullmatch(commit) or not _OID_RE.fullmatch(tree):
        raise DeliveryError("Approved candidate identity is invalid")
    return ref, commit, tree


def _repository_name(repo: sources.Repository) -> str:
    try:
        origin = sources._github_origin(repo)
    except sources.SourceError as exc:
        raise DeliveryError("Repository identity could not be read") from exc
    if origin is None:
        raise DeliveryError("A GitHub origin is required for a portable delivery receipt")
    return f"{origin[0]}/{origin[1]}"


def create_receipt(
    repo: sources.Repository,
    store: Store,
    run_id: str,
    *,
    scenario_sha256: str | None = None,
) -> dict[str, Any]:
    """Build the canonical versioned receipt from a currently approved run."""
    try:
        state = store.load(run_id)
        spec = store.get_artifact(run_id, "spec")
        pinned = store.get_artifact(run_id, "preview")
        verified = store.get_artifact(run_id, "verify")
    except StateError as exc:
        raise DeliveryError("Run has no valid reviewed verification chain") from exc
    if state.get("run_id") != run_id or state.get("revision") != pinned.get("revision"):
        raise DeliveryError("Run and preview source identity do not match")
    if any(state["stages"][stage]["status"] != "passed" for stage in ("spec", "preview", "verify")):
        raise DeliveryError("Specification, preview, and verification must all pass")
    approval = Store.operator_approval_status(state, "verify")
    if approval not in {"approved", "not_required"}:
        raise DeliveryError("Verification has a missing or stale operator approval")
    verify_checks = verified.get("checks")
    deterministic = verified.get("deterministic_checks")
    saved_checks = state.get("checks", {}).get("verify")
    review = state.get("reviews", {}).get("verify")
    if (
        not isinstance(verify_checks, list)
        or not verify_checks
        or any(not isinstance(item, dict) or item.get("passed") is not True for item in verify_checks)
        or not isinstance(deterministic, list)
        or any(not isinstance(item, dict) or item.get("passed") is not True for item in deterministic)
        or not isinstance(saved_checks, list)
        or any(not isinstance(item, dict) or item.get("passed") is not True for item in saved_checks)
        or not isinstance(review, dict)
        or review.get("verdict") != "PASS"
    ):
        raise DeliveryError("Verification evidence is incomplete or blocked")
    stored_scenario = pinned.get("operator_scenario_sha256")
    if stored_scenario is not None and not _SHA256_RE.fullmatch(str(stored_scenario)):
        raise DeliveryError("Pinned operator scenario identity is invalid")
    if scenario_sha256 is not None and scenario_sha256 != stored_scenario:
        raise DeliveryError("Operator scenario does not match the reviewed preview")
    if stored_scenario is not None and scenario_sha256 != stored_scenario:
        raise DeliveryError("The approved operator scenario must be supplied for receipt verification")
    if verified.get("operator_scenario_sha256") != stored_scenario:
        raise DeliveryError("Verification did not use the reviewed operator scenario")
    preview_scenario_checks = pinned.get("operator_scenario_checks", [])
    verified_scenario_checks = verified.get("operator_scenario_checks", [])
    if stored_scenario is None:
        scenario_ok = preview_scenario_checks == [] and verified_scenario_checks == []
    else:
        scenario_ids = [
            item.get("id") for item in preview_scenario_checks if isinstance(item, dict)
        ]
        verified_ids = [
            item.get("id") for item in verified_scenario_checks if isinstance(item, dict)
        ]
        scenario_ok = (
            bool(scenario_ids)
            and scenario_ids == verified_ids
            and len(scenario_ids) == len(set(scenario_ids))
            and all(
                isinstance(item, dict) and item.get("passed") is True
                for item in [*preview_scenario_checks, *verified_scenario_checks]
            )
        )
    if not scenario_ok:
        raise DeliveryError("Operator scenario results are missing, failed, or inconsistent")
    ref, commit, tree = _live_candidate(repo, run_id)
    if commit != pinned.get("commit") or tree != pinned.get("tree"):
        raise DeliveryError("Live candidate ref differs from the reviewed preview")
    try:
        sources.git_run(repo.root, "cat-file", "-e", f"{state['revision']}^{{commit}}")
        normalized_recipe = preview.normalize_recipe(pinned.get("recipe"))
    except (sources.SourceError, preview.PreviewError, KeyError) as exc:
        raise DeliveryError("Approved base or recipe input is unavailable") from exc
    if (
        canonical_sha256(normalized_recipe) != pinned.get("recipe_digest")
        or verified.get("recipe_digest") != pinned.get("recipe_digest")
        or verified.get("snapshot_digest") != pinned.get("snapshot_digest")
    ):
        raise DeliveryError("Approved recipe or verification identity differs from the reviewed preview")
    try:
        from .workflow import _snapshot_manifest

        from .workflow import Factory, _snapshot_manifest

        verifier = object.__new__(Factory)
        verifier.repo = repo
        snapshot_path = Factory._verified_snapshot(verifier, pinned, run_id)
        manifest = _snapshot_manifest(snapshot_path)
    except (KeyError, OSError, ValueError, RuntimeError) as exc:
        raise DeliveryError("Approved preview snapshot could not be re-read") from exc
    if canonical_sha256(manifest) != pinned.get("snapshot_digest") or manifest != pinned.get("snapshot_manifest"):
        raise DeliveryError("Approved snapshot bytes differ from the reviewed digest")
    check_rows = []
    for kind, values in (("recipe", verify_checks), ("deterministic", deterministic)):
        for item in values:
            identifier = item.get("id")
            passed = item.get("passed")
            if not isinstance(identifier, str) or type(passed) is not bool:
                raise DeliveryError("Verification check identity is invalid")
            row = {"kind": kind, "id": identifier, "passed": passed}
            if isinstance(item.get("category"), str):
                row["category"] = item["category"]
            check_rows.append(row)
    for item in verified_scenario_checks:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or type(item.get("passed")) is not bool:
            raise DeliveryError("Operator scenario verification evidence is invalid")
        check_rows.append({"kind": "operator_scenario", "id": item["id"], "passed": item["passed"]})
    artifact_rows = {}
    for stage in ("spec", "preview", "verify"):
        record = state["stages"][stage]
        for field in ("artifact_sha256", "review_sha256"):
            digest = record.get(field)
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise DeliveryError("Reviewed stage provenance is incomplete")
            artifact_rows[f"{stage}_{field}"] = digest
    health = pinned.get("health")
    image_id = health.get("image_id") if isinstance(health, dict) else None
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise DeliveryError("Pinned preview image identity is invalid")
    payload = {
        "schema_version": RECEIPT_VERSION,
        "kind": "dark-factory-verification-receipt",
        "identity": {
            "run_id": run_id,
            "repository": _repository_name(repo),
            "base_revision": state["revision"],
            "candidate_ref": ref,
            "candidate_sha": commit,
            "candidate_tree": tree,
            "recipe_sha256": pinned.get("recipe_digest"),
            "image_id": image_id,
            "snapshot_sha256": pinned.get("snapshot_digest"),
            "operator_scenario_sha256": stored_scenario,
        },
        "verification": {
            "verdict": "PASS",
            "operator_approval": approval,
            "checks": check_rows,
        },
        "provenance": artifact_rows,
    }
    payload["receipt_sha256"] = canonical_sha256(payload)
    return payload


def verify_receipt(value: Any) -> dict[str, Any]:
    """Verify the portable receipt's integrity and strict supported schema."""
    if not isinstance(value, dict) or set(value) != {
        "schema_version", "kind", "identity", "verification", "provenance", "receipt_sha256"
    }:
        raise DeliveryError("Receipt has an unsupported shape")
    if type(value.get("schema_version")) is not int or value["schema_version"] != RECEIPT_VERSION:
        raise DeliveryError("Receipt version is unsupported")
    if value.get("kind") != "dark-factory-verification-receipt":
        raise DeliveryError("Receipt kind is unsupported")
    digest = value.get("receipt_sha256")
    unsigned = {key: item for key, item in value.items() if key != "receipt_sha256"}
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest) or canonical_sha256(unsigned) != digest:
        raise DeliveryError("Receipt digest does not match its contents")
    identity = value.get("identity")
    verification = value.get("verification")
    provenance = value.get("provenance")
    if not isinstance(identity, dict) or set(identity) != {
        "run_id", "repository", "base_revision", "candidate_ref", "candidate_sha", "candidate_tree",
        "recipe_sha256", "image_id", "snapshot_sha256", "operator_scenario_sha256"
    }:
        raise DeliveryError("Receipt identity is malformed")
    if (
        not isinstance(identity.get("run_id"), str)
        or not _RUN_ID_RE.fullmatch(identity["run_id"])
        or not isinstance(identity.get("repository"), str)
        or not _REPO_RE.fullmatch(identity["repository"])
        or any(not isinstance(identity.get(key), str) or not _OID_RE.fullmatch(identity[key]) for key in ("base_revision", "candidate_sha", "candidate_tree"))
        or not isinstance(identity.get("candidate_ref"), str)
        or identity["candidate_ref"] != f"refs/heads/factory/{identity['run_id']}"
        or any(not isinstance(identity.get(key), str) or not _SHA256_RE.fullmatch(identity[key]) for key in ("recipe_sha256", "snapshot_sha256"))
        or not isinstance(identity.get("image_id"), str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity["image_id"])
        or (identity.get("operator_scenario_sha256") is not None and (not isinstance(identity["operator_scenario_sha256"], str) or not _SHA256_RE.fullmatch(identity["operator_scenario_sha256"])) )
    ):
        raise DeliveryError("Receipt identity fields are invalid")
    if (
        not isinstance(verification, dict)
        or set(verification) != {"verdict", "operator_approval", "checks"}
        or verification.get("verdict") != "PASS"
        or not isinstance(verification.get("operator_approval"), str)
        or verification.get("operator_approval") not in {"approved", "not_required"}
    ):
        raise DeliveryError("Receipt verdict or approval is invalid")
    checks = verification.get("checks")
    if not isinstance(checks, list) or not checks or any(
        not isinstance(item, dict)
        or set(item) - {"kind", "id", "passed", "category"}
        or not isinstance(item.get("kind"), str)
        or item.get("kind") not in {"recipe", "deterministic", "operator_scenario"}
        or not isinstance(item.get("id"), str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}", item["id"])
        or type(item.get("passed")) is not bool
        or item.get("passed") is not True
        or (
            "category" in item
            and (
                not isinstance(item.get("category"), str)
                or item.get("category") not in {"static", "acceptance", "red_team"}
            )
        )
        for item in checks
    ):
        raise DeliveryError("Receipt contains an invalid or failed check")
    if len({(item["kind"], item["id"]) for item in checks}) != len(checks):
        raise DeliveryError("Receipt check identities are duplicated")
    if not isinstance(provenance, dict) or set(provenance) != {
        f"{stage}_{field}" for stage in ("spec", "preview", "verify") for field in ("artifact_sha256", "review_sha256")
    } or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in provenance.values()):
        raise DeliveryError("Receipt provenance is malformed")
    return value


def load_receipt(path: Path | str) -> dict[str, Any]:
    return verify_receipt(_checked_json(Path(path), MAX_RECEIPT_BYTES, "Receipt"))


def verify_receipt_against_run(
    value: Any,
    repo: sources.Repository,
    store: Store,
    *,
    scenario_sha256: str | None = None,
) -> dict[str, Any]:
    verified = verify_receipt(value)
    expected = create_receipt(
        repo,
        store,
        verified["identity"]["run_id"],
        scenario_sha256=scenario_sha256,
    )
    if verified != expected:
        raise DeliveryError("Receipt does not match the current local approved run")
    return verified


def _write_new_json(path: Path, value: dict[str, Any]) -> None:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise DeliveryError("Local delivery record already exists")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(temporary, flags, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    except FileExistsError as exc:
        raise DeliveryError("Local delivery record already exists") from exc
    except OSError as exc:
        raise DeliveryError("Local delivery record could not be saved safely") from exc
    finally:
        temporary.unlink(missing_ok=True)


def create_draft_pr_plan(
    repo: sources.Repository,
    store: Store,
    run_id: str,
    *,
    target_repository: str,
    target_ref: str,
    target_sha: str,
    receipt: Any | None = None,
    scenario_sha256: str | None = None,
) -> dict[str, Any]:
    """Save an idempotent local Draft PR plan without contacting a remote."""
    current = create_receipt(repo, store, run_id, scenario_sha256=scenario_sha256)
    if receipt is not None and verify_receipt(receipt) != current:
        raise DeliveryError("Supplied receipt is stale or belongs to another run")
    identity = current["identity"]
    current_state = store.load(run_id)
    if Store.operator_approval_status(current_state, "verify") != "approved":
        raise DeliveryError("Draft PR planning requires explicit current operator approval")
    if (
        not isinstance(target_repository, str)
        or not _REPO_RE.fullmatch(target_repository)
        or target_repository.casefold() != identity["repository"].casefold()
    ):
        raise DeliveryError("Target repository does not match the verified source")
    if not isinstance(target_ref, str) or len(target_ref) > 200 or target_ref.startswith("-") or any(ord(c) < 32 for c in target_ref):
        raise DeliveryError("Target ref is invalid")
    try:
        sources.git_run(repo.root, "check-ref-format", f"refs/heads/{target_ref}")
        actual_target = sources.git_run(repo.root, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{target_ref}^{{commit}}")
        actual_target_sha = actual_target.stdout.decode("ascii", "strict").strip()
    except (sources.SourceError, UnicodeDecodeError) as exc:
        raise DeliveryError("Target ref is unavailable in the local repository") from exc
    if not isinstance(target_sha, str) or not _OID_RE.fullmatch(target_sha) or actual_target_sha != target_sha or target_sha != identity["base_revision"]:
        raise DeliveryError("Target ref SHA is stale or differs from the approved base")
    plan: dict[str, Any] = {
        "schema_version": 1,
        "kind": "dark-factory-draft-pr-plan",
        "run_id": run_id,
        "target": {"repository": target_repository, "ref": target_ref, "sha": target_sha},
        "head": {"repository": identity["repository"], "ref": identity["candidate_ref"], "sha": identity["candidate_sha"]},
        "receipt_sha256": current["receipt_sha256"],
        "approval": {"verification": current["verification"]["operator_approval"], "verdict": "PASS"},
    }
    plan["plan_sha256"] = canonical_sha256(plan)
    destination = store.run_dir(run_id) / "draft-pr-plan.json"
    if destination.exists():
        existing = _checked_json(destination, MAX_RECEIPT_BYTES, "Draft PR plan")
        if existing == plan:
            return existing
        raise DeliveryError("A different Draft PR plan already exists for this run")
    _write_new_json(destination, plan)
    return plan


class LocalProviderAdapter:
    """An offline provider contract that records ready/stopped state only."""

    def __init__(self, repo: sources.Repository, store: Store, run_id: str):
        self.repo = repo
        self.store = store
        self.run_id = run_id
        self.path = store.run_dir(run_id) / "provider-local.json"

    def start(self, *, expires_at: int, now: int | None = None, scenario_sha256: str | None = None) -> dict[str, Any]:
        clock = int(time.time()) if now is None else now
        if type(clock) is not int:
            raise DeliveryError("Local provider clock is invalid")
        if Store.operator_approval_status(self.store.load(self.run_id), "verify") != "approved":
            raise DeliveryError("Local provider input requires explicit current operator approval")
        receipt = create_receipt(self.repo, self.store, self.run_id, scenario_sha256=scenario_sha256)
        identity = receipt["identity"]
        if type(expires_at) is not int or not clock < expires_at <= clock + MAX_PROVIDER_TTL_SECONDS:
            raise DeliveryError("Local provider approval is expired or exceeds the allowed lifetime")
        value: dict[str, Any] = {
            "schema_version": 1,
            "kind": "dark-factory-local-provider",
            "state": "ready",
            "run_id": self.run_id,
            "repository": identity["repository"],
            "source_revision": identity["base_revision"],
            "candidate_ref": identity["candidate_ref"],
            "candidate_sha": identity["candidate_sha"],
            "receipt_sha256": receipt["receipt_sha256"],
            "created_at": clock,
            "expires_at": expires_at,
        }
        value["record_sha256"] = canonical_sha256(value)
        if self.path.exists():
            existing = _checked_json(self.path, MAX_RECEIPT_BYTES, "Local provider record")
            self._validate_record(existing)
            previous = {key: item for key, item in existing.items() if key not in {"created_at", "record_sha256"}}
            requested = {key: item for key, item in value.items() if key not in {"created_at", "record_sha256"}}
            if (
                existing["run_id"] == self.run_id
                and existing["state"] == "ready"
                and previous == requested
                and clock < existing["expires_at"]
            ):
                return existing
            raise DeliveryError("Local provider lifecycle already differs from this request")
        _write_new_json(self.path, value)
        return value

    def stop(self, *, now: int | None = None) -> dict[str, Any]:
        clock = int(time.time()) if now is None else now
        if type(clock) is not int:
            raise DeliveryError("Local provider clock is invalid")
        if not self.path.exists():
            raise DeliveryError("Local provider lifecycle has not started")
        value = _checked_json(self.path, MAX_RECEIPT_BYTES, "Local provider record")
        self._validate_record(value)
        if value["run_id"] != self.run_id:
            raise DeliveryError("Local provider record belongs to another run")
        if value["state"] == "stopped":
            return value
        value = dict(value)
        value["state"] = "stopped"
        value["stopped_at"] = clock
        value.pop("record_sha256", None)
        value["record_sha256"] = canonical_sha256(value)
        temporary = self.path.with_name(f".{self.path.name}.{time.time_ns()}.tmp")
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            raise DeliveryError("Local provider stop could not be recorded") from exc
        finally:
            temporary.unlink(missing_ok=True)
        return value

    def validate(self, *, now: int | None = None, scenario_sha256: str | None = None) -> dict[str, Any]:
        clock = int(time.time()) if now is None else now
        if type(clock) is not int:
            raise DeliveryError("Local provider clock is invalid")
        if not self.path.exists():
            raise DeliveryError("Local provider lifecycle has not started")
        value = _checked_json(self.path, MAX_RECEIPT_BYTES, "Local provider record")
        self._validate_record(value)
        receipt = create_receipt(self.repo, self.store, self.run_id, scenario_sha256=scenario_sha256)
        identity = receipt["identity"]
        if any(value.get(key) != expected for key, expected in {
            "repository": identity["repository"],
            "source_revision": identity["base_revision"],
            "candidate_ref": identity["candidate_ref"],
            "candidate_sha": identity["candidate_sha"],
            "receipt_sha256": receipt["receipt_sha256"],
        }.items()):
            raise DeliveryError("Local provider request is bound to a different candidate or evidence")
        if value["state"] == "stopped":
            raise DeliveryError("Local provider request has been stopped")
        if type(value["expires_at"]) is not int or clock >= value["expires_at"]:
            raise DeliveryError("Local provider approval has expired")
        return value

    @staticmethod
    def _validate_record(value: Any) -> None:
        if (
            not isinstance(value, dict)
            or type(value.get("schema_version")) is not int
            or value.get("schema_version") != 1
            or value.get("kind") != "dark-factory-local-provider"
        ):
            raise DeliveryError("Local provider record is unsupported")
        required = {
            "schema_version", "kind", "state", "run_id", "repository", "source_revision",
            "candidate_ref", "candidate_sha", "receipt_sha256", "created_at", "expires_at", "record_sha256",
        }
        if value.get("state") == "stopped":
            required.add("stopped_at")
        if set(value) != required:
            raise DeliveryError("Local provider record fields are invalid")
        digest = value.get("record_sha256")
        unsigned = {key: item for key, item in value.items() if key != "record_sha256"}
        if not isinstance(digest, str) or canonical_sha256(unsigned) != digest:
            raise DeliveryError("Local provider record digest is invalid")
        if not isinstance(value.get("state"), str) or value.get("state") not in {"ready", "stopped"}:
            raise DeliveryError("Local provider lifecycle state is invalid")
        if (
            not isinstance(value.get("run_id"), str)
            or not _RUN_ID_RE.fullmatch(value["run_id"])
            or not isinstance(value.get("repository"), str)
            or not _REPO_RE.fullmatch(value["repository"])
            or any(not isinstance(value.get(key), str) or not _OID_RE.fullmatch(value[key]) for key in ("source_revision", "candidate_sha"))
            or value.get("candidate_ref") != f"refs/heads/factory/{value['run_id']}"
            or any(not isinstance(value.get(key), str) or not _SHA256_RE.fullmatch(value[key]) for key in ("receipt_sha256", "record_sha256"))
            or type(value.get("created_at")) is not int
            or type(value.get("expires_at")) is not int
            or not value["created_at"] < value["expires_at"] <= value["created_at"] + MAX_PROVIDER_TTL_SECONDS
            or (value.get("state") == "stopped" and type(value.get("stopped_at")) is not int)
            or (value.get("state") == "stopped" and value["stopped_at"] < value["created_at"])
        ):
            raise DeliveryError("Local provider record identity is invalid")
