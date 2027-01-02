"""Local, no-egress Docker previews for exported source snapshots.

Recipes are explicit operator-authored JSON. Commands are always passed as
argv vectors; this module never interpolates values into a shell command.
Only the exported snapshot is mounted in the preview container, read-only.
"""

from __future__ import annotations

import base64
import http.server
import json
import math
import os
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from . import codekb_draft, conditions, expectations, sources, storage
from .agents import STOP_REQUESTED


MAX_RECIPE_BYTES = 64 * 1024
MAX_SNAPSHOT_FILES = 20_000
MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024
MAX_ARGUMENTS = 128
MAX_ARGUMENT_LENGTH = 4_096
MAX_ARGUMENT_BYTES = 16 * 1024
MAX_CHECKS = 100
MAX_DESCRIPTION_LENGTH = 500
MAX_ACCEPTANCE_CONTRACT_PATH_LENGTH = 1_024
MAX_ACCEPTANCE_FORMAT_LENGTH = 128
MAX_ACCEPTANCE_PROPERTIES = 32
MAX_ACCEPTANCE_PROPERTY_ID_LENGTH = 64
MAX_REGRESSION_PATHS_PER_CHECK = 64
MAX_REGRESSION_PATHS_TOTAL = 512
MAX_HEALTH_PATH_LENGTH = 2_048
MAX_REQUEST_PATH_LENGTH = 4_096
MAX_EVIDENCE_BYTES = 4_096
MAX_REPORTED_CHECK_BYTES = 2_147_483_647
MAX_REPORTED_CHECK_SECONDS = 3_600.0
MAX_PROXY_BODY_BYTES = 1_048_576
MAX_PROXY_OUTPUT_BYTES = 1_500_000
MAX_SERVE_TTL_SECONDS = 86_400
DEFAULT_SERVE_TTL_SECONDS = 3_600
DEFAULT_CHECK_TIMEOUT = 30.0
MAX_CHECK_TIMEOUT = 120.0
# The designated repository test runs a whole suite, so it may take longer.
MAX_REPOSITORY_TEST_TIMEOUT = 1_800.0
MAX_REPOSITORY_TEST_OUTPUT_BYTES = 8_192
MAX_WAIVE_REASON_LENGTH = 500
# name: (default, maximum). A recipe may raise a limit, never lower or remove it.
SANDBOX_LIMITS = {
    "memory_mb": (512, 8_192),
    "cpus": (1, 8),
    "pids": (64, 4_096),
    "tmpfs_mb": (64, 4_096),
}
HEALTH_TIMEOUT = 30.0
HEALTH_REQUEST_TIMEOUT = 2.0
_DOCKER_TIMEOUT = 15.0
# How long to read leftover output once a command had to be stopped.
_STOPPED_DRAIN_SECONDS = 1.0
# How long to look for a container whose ``docker run`` was cut short.
_START_SETTLE_SECONDS = 10.0
# Bound all read-only removal checks together, including any wait for --rm.
_REMOVE_SETTLE_SECONDS = 8.0
_IMAGE_INSPECT_FORMAT = "{{.Id}}"
_CONTEXT_ENDPOINT_FORMAT = "{{.Endpoints.docker.Host}}"

_IMAGE_COMPONENT_RE = re.compile(r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*\Z")
_IMAGE_DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")
_IMAGE_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONTEXT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_CONTRACT_PROPERTY_ID_RE = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_CATEGORIES = {"static", "acceptance", "red_team"}
_BASELINE_MODES = frozenset({"compare", "not_applicable"})
_BASELINE_COMPARISON_STATUSES = frozenset(
    {
        "comparison_absent",
        "not_applicable",
        "comparison_unknown",
        "both_passed",
        "both_failed",
        "baseline_only_pass",
        "candidate_only_pass",
    }
)
_BASELINE_UNAVAILABLE_REASONS = frozenset(
    {"snapshot_unavailable", "startup_unavailable", "image_unavailable", "result_unavailable"}
)
_CONDITION_DIAGNOSTIC_IDS = frozenset({"format_mismatch", "missing_expected_field"})
_DIAGNOSTIC_PAIRS = frozenset(
    {
        ("reported", "exit_nonzero"),
        ("reported", "timeout"),
        ("suppressed", "diagnostic_suppressed"),
        ("absent", "no_diagnostic"),
    }
    | {("reported", identifier) for identifier in _CONDITION_DIAGNOSTIC_IDS}
)
_DIAGNOSTIC_MARKER_PREFIX = "factory-diagnostic:"
_RECIPE_KEYS = {"version", "image", "argv", "port", "health_path", "checks"}
_OPTIONAL_RECIPE_KEYS = {"sandbox", "repository_test"}
_CHECK_KEYS = {
    "id",
    "category",
    "description",
    "argv",
    "timeout_seconds",
    "acceptance_contract",
    "diagnostic_ids",
    "baseline_mode",
    "regression_paths",
}
_CONTRACT_SHELL_META = frozenset(";&|`$(){}[]!#'\"~%")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----.*?"
    r"-----END (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    re.DOTALL,
)
_TOKEN_RES = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|credentials?|private[_-]?key|password|passwd|secret|"
    r"token|authorization|cookie|aws_secret_access_key)\b\s*[:=]\s*)"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)"
)
_AUTH_CREDENTIAL_RE = re.compile(
    r"(?i)(\b(?:authorization|proxy-authorization)\b\s*[:=]\s*)"
    r"(?:\"(?:bearer|basic)\s+[^\"\r\n]*\"|"
    r"'(?:bearer|basic)\s+[^'\r\n]*'|"
    r"(?:bearer|basic)\s+[^\s,;]+)"
)
_ARG_SECRET_RE = re.compile(
    r"(?i)(?:^|[=:_-])(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|credentials?|private[_-]?key|password|passwd|secret|"
    r"token|authorization|cookie)(?:$|[=:_-])"
)
_SECRET_ENV_NAME_RE = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?key|auth(?:orization)?|"
    r"cookie|credentials?|private[_-]?key|passwd|password|secret|token)(?:$|[_-])"
)
_URL_CREDENTIAL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/@\s]*@")


class PreviewError(ValueError):
    """Raised when a recipe, snapshot, or local preview cannot be handled safely."""


class RecipeError(PreviewError):
    """Raised when an operator recipe is refused on loading.

    The CLI prints this text, so it may name fields, positions and limits but
    must never contain a value or an unknown key from the recipe.
    """


class PreviewStoppedError(PreviewError):
    """Raised when a command ends early because its stage lost the run."""

    def __init__(self, message: str, *, started: bool):
        super().__init__(message)
        self.started = started


def safe_diagnostic_fields(value: Any) -> dict[str, str]:
    """Return only a recognized fixed diagnostic status and identifier pair."""
    if not isinstance(value, dict):
        return {}
    status = value.get("diagnostic_status")
    identifier = value.get("diagnostic_id")
    if not isinstance(status, str) or not isinstance(identifier, str):
        return {}
    if (status, identifier) not in _DIAGNOSTIC_PAIRS:
        return {}
    return {"diagnostic_status": status, "diagnostic_id": identifier}


def safe_check_metadata(value: Any) -> dict[str, Any]:
    """Project fixed diagnostic, baseline, and bounded process metadata."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    if "exit_code" in value:
        exit_code = value["exit_code"]
        if exit_code is None or (
            type(exit_code) is int and -(2**31) <= exit_code < 2**31
        ):
            result["exit_code"] = exit_code
    timed_out = value.get("timed_out")
    if type(timed_out) is bool:
        result["timed_out"] = timed_out
    duration = value.get("duration_seconds")
    if type(duration) is int and duration >= 0:
        result["duration_seconds"] = float(min(duration, int(MAX_REPORTED_CHECK_SECONDS)))
    elif type(duration) is float and math.isfinite(duration) and duration >= 0:
        result["duration_seconds"] = min(float(duration), MAX_REPORTED_CHECK_SECONDS)
    for stream in ("stdout", "stderr"):
        byte_count = value.get(f"{stream}_bytes")
        if type(byte_count) is int and byte_count >= 0:
            result[f"{stream}_bytes"] = min(byte_count, MAX_REPORTED_CHECK_BYTES)
        truncated = value.get(f"{stream}_truncated")
        if type(truncated) is bool:
            result[f"{stream}_truncated"] = truncated
    comparison_status = value.get("comparison_status")
    if isinstance(comparison_status, str) and comparison_status in _BASELINE_COMPARISON_STATUSES:
        result["comparison_status"] = comparison_status
    baseline_passed = value.get("baseline_passed")
    if type(baseline_passed) is bool:
        result["baseline_passed"] = baseline_passed
    baseline_reason = value.get("baseline_reason")
    if isinstance(baseline_reason, str) and baseline_reason in _BASELINE_UNAVAILABLE_REASONS:
        result["baseline_reason"] = baseline_reason
    for key in ("baseline_base_revision", "baseline_candidate_commit"):
        digest = value.get(key)
        if isinstance(digest, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", digest):
            result[key] = digest
    for key in (
        "baseline_snapshot_digest",
        "candidate_snapshot_digest",
        "baseline_recipe_digest",
        "baseline_runtime_recipe_sha256",
        "candidate_runtime_recipe_sha256",
    ):
        digest = value.get(key)
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            result[key] = digest
    image_id = value.get("comparison_image_id")
    if isinstance(image_id, str) and _IMAGE_ID_RE.fullmatch(image_id):
        result["comparison_image_id"] = image_id
    return result


def _has_empty_check_output(result: dict[str, Any]) -> bool:
    for stream in ("stdout", "stderr"):
        if (
            not isinstance(result.get(stream), str)
            or result[stream] != ""
            or type(result.get(f"{stream}_bytes")) is not int
            or result[f"{stream}_bytes"] != 0
            or type(result.get(f"{stream}_truncated")) is not bool
            or result[f"{stream}_truncated"]
        ):
            return False
    return True


def _validated_check_output(result: dict[str, Any]) -> tuple[str, str] | None:
    output: dict[str, str] = {}
    for stream in ("stdout", "stderr"):
        text = result.get(stream)
        byte_count = result.get(f"{stream}_bytes")
        truncated = result.get(f"{stream}_truncated")
        if (
            type(text) is not str
            or type(byte_count) is not int
            or type(truncated) is not bool
            or truncated
        ):
            return None
        try:
            encoded = text.encode("utf-8", "strict")
        except UnicodeEncodeError:
            return None
        if byte_count != len(encoded) or byte_count > MAX_EVIDENCE_BYTES:
            return None
        output[stream] = text
    return output["stdout"], output["stderr"]


def _approved_check_diagnostic(result: dict[str, Any], allowed_ids: Any) -> str | None:
    if (
        type(result.get("returncode")) is not int
        or result["returncode"] == 0
        or result.get("timed_out") is not False
        or not isinstance(allowed_ids, list)
        or not allowed_ids
        or any(
            type(identifier) is not str or identifier not in _CONDITION_DIAGNOSTIC_IDS
            for identifier in allowed_ids
        )
        or len(set(allowed_ids)) != len(allowed_ids)
    ):
        return None
    output = _validated_check_output(result)
    if output is None:
        return None
    stdout, stderr = output
    if bool(stdout) == bool(stderr):
        return None
    marker = stdout if stdout else stderr
    for identifier in _CONDITION_DIAGNOSTIC_IDS:
        if identifier in allowed_ids and marker == f"{_DIAGNOSTIC_MARKER_PREFIX}{identifier}\n":
            return identifier
    return None


def _failed_check_diagnostic(
    result: dict[str, Any], allowed_ids: Any = None
) -> dict[str, str]:
    empty_output = _has_empty_check_output(result)
    if type(result.get("timed_out")) is bool and result["timed_out"]:
        if empty_output:
            return {"diagnostic_status": "reported", "diagnostic_id": "timeout"}
        return {"diagnostic_status": "suppressed", "diagnostic_id": "diagnostic_suppressed"}
    if type(result.get("timed_out")) is not bool:
        if empty_output:
            return {"diagnostic_status": "absent", "diagnostic_id": "no_diagnostic"}
        return {"diagnostic_status": "suppressed", "diagnostic_id": "diagnostic_suppressed"}
    return_code = result.get("returncode")
    if type(return_code) is int and return_code != 0:
        identifier = _approved_check_diagnostic(result, allowed_ids)
        if identifier is not None:
            return {"diagnostic_status": "reported", "diagnostic_id": identifier}
        if not empty_output:
            return {"diagnostic_status": "suppressed", "diagnostic_id": "diagnostic_suppressed"}
        return {"diagnostic_status": "reported", "diagnostic_id": "exit_nonzero"}
    if not empty_output:
        return {"diagnostic_status": "suppressed", "diagnostic_id": "diagnostic_suppressed"}
    return {"diagnostic_status": "absent", "diagnostic_id": "no_diagnostic"}


class _DuplicateRecipeKey(ValueError):
    pass


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateRecipeKey("duplicate key")
        result[key] = value
    return result


def _safe_text(value: Any, label: str, *, max_length: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise PreviewError(f"{label} must be a nonempty string of at most {max_length} characters")
    try:
        value.encode("utf-8", "strict")
    except UnicodeEncodeError as exc:
        raise PreviewError(f"{label} must be valid UTF-8 text") from exc
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise PreviewError(f"{label} must not contain control characters")
    return value


def _image_reference(value: Any) -> str:
    image = _safe_text(value, "image", max_length=255)
    if image != image.strip() or image.startswith("-") or "://" in image:
        raise PreviewError("image must be a local Docker image reference")
    if _IMAGE_ID_RE.fullmatch(image):
        return image

    name, separator, digest = image.partition("@")
    if separator and (not digest or not _DIGEST_RE.fullmatch(digest)):
        raise PreviewError("image digest must be a lowercase sha256 digest")
    if "@" in digest:
        raise PreviewError("image reference contains multiple digests")

    last_slash = name.rfind("/")
    last_colon = name.rfind(":")
    tag: str | None = None
    if last_colon > last_slash:
        name, tag = name[:last_colon], name[last_colon + 1 :]
        if not _IMAGE_TAG_RE.fullmatch(tag):
            raise PreviewError("image tag is invalid")

    if not name or len(name) > 230:
        raise PreviewError("image name is invalid")
    parts = name.split("/")
    if any(not part for part in parts):
        raise PreviewError("image name is invalid")

    # A first component containing a dot, colon, or "localhost" is a registry.
    first = parts[0]
    has_registry = len(parts) > 1 and (
        "." in first or ":" in first or first == "localhost"
    )
    if has_registry:
        host = first
        port: str | None = None
        if ":" in host:
            host, port = host.rsplit(":", 1)
            if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
                raise PreviewError("image registry port is invalid")
        if not _IMAGE_DOMAIN_RE.fullmatch(host):
            raise PreviewError("image registry host is invalid")
        component_parts = parts[1:]
    else:
        component_parts = parts

    if not component_parts or any(not _IMAGE_COMPONENT_RE.fullmatch(part) for part in component_parts):
        raise PreviewError("image name is invalid")
    return image


def _argv(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > MAX_ARGUMENTS:
        raise PreviewError(f"{label} must be a nonempty argv list of at most {MAX_ARGUMENTS} items")
    result: list[str] = []
    total_bytes = 0
    for index, item in enumerate(value):
        arg = _safe_text(item, f"{label}[{index}]", max_length=MAX_ARGUMENT_LENGTH)
        if arg != arg.strip():
            raise PreviewError(f"{label}[{index}] must not have surrounding whitespace")
        if (
            _ARG_SECRET_RE.search(arg)
            or _URL_CREDENTIAL_RE.search(arg)
            or any(token_re.search(arg) for token_re in _TOKEN_RES)
        ):
            raise PreviewError(f"{label} must not contain credential-like arguments")
        total_bytes += len(arg.encode("utf-8"))
        result.append(arg)
    if total_bytes > MAX_ARGUMENT_BYTES:
        raise PreviewError(f"{label} exceeds the argv size limit")
    return result


def _health_path(value: Any) -> str:
    path = _safe_text(value, "health_path", max_length=MAX_HEALTH_PATH_LENGTH)
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "#" in path:
        raise PreviewError("health_path must be an absolute URL path")
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or not parsed.path.startswith("/"):
        raise PreviewError("health_path must be an absolute URL path")
    if (
        _SECRET_ASSIGNMENT_RE.search(path)
        or _URL_CREDENTIAL_RE.search(path)
        or any(token_re.search(path) for token_re in _TOKEN_RES)
    ):
        raise PreviewError("health_path must not contain credential-like data")
    return path


def _contract_text(value: Any, label: str, *, max_length: int) -> str:
    text = _safe_text(value, label, max_length=max_length)
    if text != text.strip() or any(char.isspace() and char != " " for char in text):
        raise PreviewError(f"{label} must not have surrounding or non-space whitespace")
    if any(unicodedata.category(char).startswith("C") for char in text):
        raise PreviewError(f"{label} must not contain control or non-text characters")
    if (
        _SECRET_ASSIGNMENT_RE.search(text)
        or _AUTH_CREDENTIAL_RE.search(text)
        or _PRIVATE_KEY_RE.search(text)
        or _URL_CREDENTIAL_RE.search(text)
        or any(token_re.search(text) for token_re in _TOKEN_RES)
        or sources._contains_obvious_secret(text)
    ):
        raise PreviewError(f"{label} must not contain credential-like data")
    return text


def _acceptance_contract(value: Any, label: str) -> dict[str, Any]:
    # conditions is optional; contracts without it keep their normalized form and digest.
    if not isinstance(value, dict) or set(value) - {"conditions"} != {"path", "expected_format", "properties"}:
        raise PreviewError(
            f"{label} must contain exactly path, expected_format, and properties"
        )

    path = _contract_text(
        value["path"],
        f"{label}.path",
        max_length=MAX_ACCEPTANCE_CONTRACT_PATH_LENGTH,
    )
    basename = path.rsplit("/", 1)[-1].casefold()
    if (
        not sources._safe_relative_path(path)
        or sources._is_sensitive_path(path)
        # Source analysis may inspect these exact templates after content
        # scanning; public contract metadata must not point at credential files.
        or basename in {".env.example", ".env.sample", ".env.template"}
    ):
        raise PreviewError(f"{label}.path must be a non-sensitive repository-relative path")
    components = path.split("/")
    if (
        len(components) > 32
        or any(len(component) > 255 for component in components)
        or any(sources._windows_component_violations(component) for component in components)
        or any(char in _CONTRACT_SHELL_META for char in path)
        or any(component.startswith("-") for component in components)
    ):
        raise PreviewError(f"{label}.path contains an unsafe repository path component")

    expected_format = _contract_text(
        value["expected_format"],
        f"{label}.expected_format",
        max_length=MAX_ACCEPTANCE_FORMAT_LENGTH,
    )
    if not all(char.isalnum() or char in " ._:/,+()-" for char in expected_format):
        raise PreviewError(f"{label}.expected_format must be bounded plain format text")

    properties = value["properties"]
    if (
        not isinstance(properties, list)
        or not properties
        or len(properties) > MAX_ACCEPTANCE_PROPERTIES
    ):
        raise PreviewError(
            f"{label}.properties must contain 1 to {MAX_ACCEPTANCE_PROPERTIES} property IDs"
        )
    normalized_properties = []
    seen_properties: set[str] = set()
    for index, item in enumerate(properties):
        property_id = _contract_text(
            item,
            f"{label}.properties[{index}]",
            max_length=MAX_ACCEPTANCE_PROPERTY_ID_LENGTH,
        )
        if not _CONTRACT_PROPERTY_ID_RE.fullmatch(property_id) or property_id in seen_properties:
            raise PreviewError(
                f"{label}.properties[{index}] must be a unique stable property ID"
            )
        seen_properties.add(property_id)
        normalized_properties.append(property_id)
    contract = {
        "path": path,
        "expected_format": expected_format,
        "properties": normalized_properties,
    }
    if "conditions" in value:
        try:
            contract["conditions"] = conditions.normalize(
                value["conditions"], f"{label}.conditions", _contract_text
            )
        except conditions.ConditionError as exc:
            raise PreviewError(str(exc)) from exc
    return contract


def _regression_paths(value: Any, label: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_REGRESSION_PATHS_PER_CHECK
    ):
        raise PreviewError(
            f"{label} must contain 1 to {MAX_REGRESSION_PATHS_PER_CHECK} exact repository paths"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    collision_keys: set[str] = set()
    for index, raw_path in enumerate(value):
        path = _contract_text(
            raw_path, f"{label}[{index}]", max_length=MAX_ACCEPTANCE_CONTRACT_PATH_LENGTH
        )
        components = path.split("/")
        collision_key = unicodedata.normalize("NFC", path).casefold()
        if (
            not sources._safe_relative_path(path)
            or sources._is_sensitive_path(path)
            or path.rsplit("/", 1)[-1].casefold() in {".env.example", ".env.sample", ".env.template"}
            or len(components) > 32
            or any(len(component) > 255 for component in components)
            or any(sources._windows_component_violations(component) for component in components)
            or any(component.startswith("-") for component in components)
            or any(char in path for char in "*?[]")
            or path in seen
            or collision_key in collision_keys
        ):
            raise PreviewError(
                f"{label}[{index}] must be a unique, safe exact repository path without a glob"
            )
        seen.add(path)
        collision_keys.add(collision_key)
        normalized.append(path)
    return sorted(normalized)


def _sandbox(value: Any) -> dict[str, int]:
    if not isinstance(value, dict) or not value or set(value) - set(SANDBOX_LIMITS):
        raise PreviewError("sandbox may set only memory_mb, cpus, pids, and tmpfs_mb")
    result = {}
    for field, (default, maximum) in SANDBOX_LIMITS.items():
        limit = value.get(field, default)
        if type(limit) is not int or not default <= limit <= maximum:
            raise PreviewError(f"sandbox.{field} must be an integer from its default to its documented maximum")
        result[field] = limit
    return result


def _repository_test(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) not in ({"check_id"}, {"waive_reason"}):
        raise PreviewError("repository_test must contain exactly check_id or waive_reason")
    if "check_id" in value:
        check_id = _safe_text(value["check_id"], "repository_test.check_id", max_length=64)
        return {"check_id": check_id}
    return {
        "waive_reason": _contract_text(
            value["waive_reason"], "repository_test.waive_reason", max_length=MAX_WAIVE_REASON_LENGTH
        )
    }


def normalize_recipe(recipe: Any) -> dict[str, Any]:
    """Validate a recipe and return a stable JSON-ready normalized copy."""
    if not isinstance(recipe, dict) or set(recipe) - _OPTIONAL_RECIPE_KEYS != _RECIPE_KEYS:
        raise PreviewError(
            "recipe must contain exactly version, image, argv, port, health_path, and checks"
        )
    if type(recipe["version"]) is not int or recipe["version"] != 1:
        raise PreviewError("recipe version must be integer 1")
    image = _image_reference(recipe["image"])
    command = _argv(recipe["argv"], "argv")
    port = recipe["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise PreviewError("port must be an integer from 1 to 65535")
    health_path = _health_path(recipe["health_path"])
    raw_checks = recipe["checks"]
    if not isinstance(raw_checks, list) or len(raw_checks) > MAX_CHECKS:
        raise PreviewError(f"checks must be a list of at most {MAX_CHECKS} items")
    sandbox = _sandbox(recipe["sandbox"]) if "sandbox" in recipe else None
    repository_test = (
        _repository_test(recipe["repository_test"]) if "repository_test" in recipe else None
    )
    test_check_id = (repository_test or {}).get("check_id")
    checks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    regression_path_total = 0
    for index, check in enumerate(raw_checks):
        if not isinstance(check, dict):
            raise PreviewError(f"checks[{index}] must be an object")
        if set(check) - _CHECK_KEYS or not {"id", "category", "description", "argv"}.issubset(check):
            raise PreviewError(f"checks[{index}] has missing or unexpected keys")
        check_id = _safe_text(check["id"], f"checks[{index}].id", max_length=64)
        if not _CHECK_ID_RE.fullmatch(check_id) or check_id in seen_ids:
            raise PreviewError(f"checks[{index}].id must be unique lowercase stable text")
        seen_ids.add(check_id)
        category = check["category"]
        if not isinstance(category, str) or category not in _CATEGORIES:
            raise PreviewError(f"checks[{index}].category must be static, acceptance, or red_team")
        regression_paths = None
        if "regression_paths" in check:
            if category != "acceptance":
                raise PreviewError(
                    f"checks[{index}].regression_paths is only valid for acceptance checks"
                )
            regression_paths = _regression_paths(
                check["regression_paths"], f"checks[{index}].regression_paths"
            )
            regression_path_total += len(regression_paths)
            if regression_path_total > MAX_REGRESSION_PATHS_TOTAL:
                raise PreviewError("recipe regression path mappings exceed the total path limit")
        description = _safe_text(
            check["description"], f"checks[{index}].description", max_length=MAX_DESCRIPTION_LENGTH
        )
        if (
            _SECRET_ASSIGNMENT_RE.search(description)
            or _URL_CREDENTIAL_RE.search(description)
            or _PRIVATE_KEY_RE.search(description)
            or any(token_re.search(description) for token_re in _TOKEN_RES)
        ):
            raise PreviewError(f"checks[{index}].description must not contain credential-like data")
        check_argv = _argv(check["argv"], f"checks[{index}].argv")
        diagnostic_ids = None
        if "diagnostic_ids" in check:
            raw_diagnostic_ids = check["diagnostic_ids"]
            if (
                not isinstance(raw_diagnostic_ids, list)
                or not 1 <= len(raw_diagnostic_ids) <= len(_CONDITION_DIAGNOSTIC_IDS)
                or any(
                    type(identifier) is not str
                    or identifier not in _CONDITION_DIAGNOSTIC_IDS
                    for identifier in raw_diagnostic_ids
                )
                or len(set(raw_diagnostic_ids)) != len(raw_diagnostic_ids)
            ):
                raise PreviewError(
                    f"checks[{index}].diagnostic_ids must list unique supported condition IDs"
                )
            diagnostic_ids = sorted(raw_diagnostic_ids)
        baseline_mode = check.get("baseline_mode")
        if "baseline_mode" in check and (
            not isinstance(baseline_mode, str) or baseline_mode not in _BASELINE_MODES
        ):
            raise PreviewError(
                f"checks[{index}].baseline_mode must be compare or not_applicable"
            )
        contract_value = check.get("acceptance_contract")
        contract = None
        if contract_value is not None:
            if category != "acceptance":
                raise PreviewError(
                    f"checks[{index}].acceptance_contract is only valid for acceptance checks"
                )
            contract = _acceptance_contract(
                contract_value, f"checks[{index}].acceptance_contract"
            )
        timeout = check.get("timeout_seconds", DEFAULT_CHECK_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise PreviewError(f"checks[{index}].timeout_seconds must be a finite number")
        try:
            numeric_timeout = float(timeout)
        except (OverflowError, ValueError) as exc:
            raise PreviewError(f"checks[{index}].timeout_seconds must be between 1 and {MAX_CHECK_TIMEOUT}") from exc
        MAX_SECONDS = MAX_REPOSITORY_TEST_TIMEOUT if check_id == test_check_id else MAX_CHECK_TIMEOUT
        if not math.isfinite(numeric_timeout) or not 1 <= numeric_timeout <= MAX_SECONDS:
            raise PreviewError(f"checks[{index}].timeout_seconds must be between 1 and {MAX_SECONDS}")
        normalized_check = {
            "id": check_id,
            "category": category,
            "description": description,
            "argv": check_argv,
            "timeout_seconds": numeric_timeout,
        }
        if contract is not None:
            normalized_check["acceptance_contract"] = contract
        if diagnostic_ids is not None:
            normalized_check["diagnostic_ids"] = diagnostic_ids
        if baseline_mode is not None:
            normalized_check["baseline_mode"] = baseline_mode
        if regression_paths is not None:
            normalized_check["regression_paths"] = regression_paths
        checks.append(normalized_check)
    if len(conditions.declared({"checks": checks})) > conditions.MAX_CONDITIONS_PER_RECIPE:
        raise PreviewError("recipe acceptance conditions exceed the total limit")
    if test_check_id is not None and test_check_id not in seen_ids:
        raise PreviewError("repository_test.check_id must name one of the checks")
    optional: dict[str, Any] = {}
    if sandbox is not None:
        optional["sandbox"] = sandbox
    if repository_test is not None:
        optional["repository_test"] = repository_test
    return {
        **optional,
        "version": 1,
        "image": image,
        "argv": command,
        "port": port,
        "health_path": health_path,
        "checks": checks,
    }


def subset_recipe(recipe: dict[str, Any], checks: list[dict[str, Any]]) -> dict[str, Any]:
    """The recipe with only some of its checks, for a run that Factory itself selects.

    A test designation goes with its check. Operator recipes are never rewritten,
    so a designation that names no check is still refused there.
    """
    subset = dict(recipe, checks=[dict(item) for item in checks])
    designated = (subset.get("repository_test") or {}).get("check_id")
    if designated is not None and designated not in {item["id"] for item in checks}:
        del subset["repository_test"]
    return subset


_TEST_COMMANDS = (
    ("npm", "test"), ("npm", "run", "test"), ("node", "--run", "test"), ("pnpm", "test"),
    ("pnpm", "run", "test"), ("yarn", "test"), ("yarn", "run", "test"),
)
_SCRIPT_TAIL_RE = re.compile(
    r"(?:\A|&&|;|\n)[ \t]*(?:exec[ \t]+)?(?P<command>"
    + "|".join("[ \t]+".join(map(re.escape, command)) for command in _TEST_COMMANDS)
    + r")\s*\Z"
)


# Before the final command, these can end the script with success without reaching it.
_SCRIPT_SKIP_RE = re.compile(r"\|\||<<|\\\n|\(\s*\)|\b(?:exit|exec|return|trap|alias|function)\b")
# The summary that node --test prints.
_TEST_COUNT_RE = re.compile(r"^(?:#|\u2139) tests (\d{1,9})[ \t\r]*$", re.MULTILINE)


def runs_test_command(argv: list[str]) -> bool:
    """Whether a check's exit status is that of the repository's test command.

    Accepted are the command itself, and a ``sh -c`` or ``bash -c`` script that
    ends with it. This guards against an accidental partial test run; it cannot
    prove what an operator's script does before that.
    """
    if tuple(argv) in _TEST_COMMANDS:
        return True
    if not (
        len(argv) == 3
        and argv[0] in {"sh", "bash", "/bin/sh", "/bin/bash"}
        and argv[1] in {"-c", "-ec", "-euc"}
    ):
        return False
    tail = _SCRIPT_TAIL_RE.search(argv[2])
    if tail is None or _SCRIPT_SKIP_RE.search(argv[2][:tail.start() + 1]) is not None:
        return False
    # A "#" earlier on the command's own line can turn it into a comment.
    return "#" not in argv[2][:tail.start("command")].rsplit("\n", 1)[-1]


_PEM_KEY = r"[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
_PEM_BLOCK_RE = re.compile(f"-----BEGIN {_PEM_KEY}.*?-----END {_PEM_KEY}", re.DOTALL)
_PEM_BEGIN_RE = re.compile(f"-----BEGIN {_PEM_KEY}")
_PEM_END_RE = re.compile(f"-----END {_PEM_KEY}")
# Forms that test output prints and the assignment patterns miss: a quoted field
# name, and a scheme with its token but no field name.
_QUOTED_FIELD_RE = re.compile(
    r"(?i)[\"'](?:proxy-)?(?:authorization|(?:set-)?cookie|x-api-key|api[_-]?key|(?:access|refresh|auth)[_-]?token|"
    r"token|password|passwd|secret|client[_-]?secret)[\"']\s*[:=]"
)
# A credential name, also inside a longer one such as DATABASE_PASSWORD, SECRET_KEY or apiSecret,
# and its assignment. No "." in the rest of a name, so that "password.test.mjs:5" stays.
_OUTPUT_ASSIGNMENT = (
    r"(?:authorization|cookie|api[_-]?key|access[_-]?key|private[_-]?key|token|password|passwd|secret|"
    r"credential)(?:[A-Za-z0-9_]|-[A-Za-z0-9])*[\"']?[ \t]*[:=][ \t]*"
)
# A YAML block scalar: its value is every indented line that follows.
_BLOCK_SCALAR_CREDENTIAL_RE = re.compile(
    rf"(?i){_OUTPUT_ASSIGNMENT}[|>][-+0-9]*[ \t]*(?:\n(?:[ \t]+[^\n]*)?)+"
)
_MULTILINE_CREDENTIAL_RE = re.compile(
    rf"(?i){_OUTPUT_ASSIGNMENT}[\"'`(\[{{]?[ \t]*\n\s*[^\n]*"
)
# The same on one line, for the longer names that _SECRET_ASSIGNMENT_RE does not match.
_LONG_NAME_CREDENTIAL_RE = re.compile(rf"(?i){_OUTPUT_ASSIGNMENT}\S")
# A command-line option and its value, also as two quoted items of an argument list.
_OPTION_CREDENTIAL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9-])--(?:[a-z0-9]+[-_])*(?:password|passwd|secret|token|api[-_]?key|"
    r"private[-_]?key|access[-_]?key|credentials?)(?:[-_][a-z0-9]+)*(?:=|[\"']?[ \t,]+[\"']?)[^-\s\"',]"
)
# The end of a line whose value follows on the next lines.
_VALUE_FOLLOWS_RE = re.compile(r"[:=][ \t]*(?:[|>][-+0-9]*|[\"'`(\[{])?[ \t]*\Z")
_BARE_SCHEME_RE = re.compile(
    r"\b(?i:bearer|basic)\s+(?:(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=]|[A-Za-z]+[A-Z])[A-Za-z0-9._~+/=-]{8,}"
    r"|[A-Za-z0-9._~+/=-]{16,})"
)
# A line that is only a long base64 run: key material whose markers were cut off.
_KEY_BODY_LINE_RE = re.compile(r"\A\s*[A-Za-z0-9+/]{40,}={0,2}\s*\Z")


def _without_private_keys(text: str) -> str:
    """Remove private keys, including one whose other marker was truncated away."""
    text = _PEM_BLOCK_RE.sub("[redacted]", text)
    ends = list(_PEM_END_RE.finditer(text))
    if ends:
        text = "[redacted]" + text[ends[-1].end():]
    begin = _PEM_BEGIN_RE.search(text)
    return text if begin is None else text[:begin.start()] + "[redacted]"


def _without_cut_line(text: str) -> str:
    """Drop a first line whose start, and so perhaps a credential's name, was truncated away."""
    first, _, rest = text.partition("\n")
    if not _VALUE_FOLLOWS_RE.search(first):
        return rest
    # Its value is on the next line with text, or in the indented lines of a YAML block.
    # Blank lines can come before it and inside the block.
    lines = rest.split("\n")
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    indented = index < len(lines) and lines[index][:1] in {" ", "\t"}
    index += 1
    while indented and index < len(lines) and (not lines[index].strip() or lines[index][:1] in {" ", "\t"}):
        index += 1
    return "\n".join(lines[index:])


def safe_output_tail(result: dict[str, Any]) -> str:
    """Bounded, secret-filtered tail of a check's output. It stays untrusted data."""
    parts = []
    for stream in ("stdout", "stderr"):
        text = _ANSI_RE.sub("", result.get(stream) or "")
        text = "".join(c for c in text if c in "\t\n" or unicodedata.category(c)[0] != "C")
        text = _without_private_keys(text)
        if result.get(f"{stream}_truncated"):
            text = _without_cut_line(text)
        # Before the lines are screened one by one: a value can be on the line after its name.
        for pattern in (_BLOCK_SCALAR_CREDENTIAL_RE, _MULTILINE_CREDENTIAL_RE):
            text = pattern.sub("[lines withheld: they look like a credential]", text)
        lines = []
        for line in text.split("\n"):
            if (
                _SECRET_ASSIGNMENT_RE.search(line)
                or _AUTH_CREDENTIAL_RE.search(line)
                or _URL_CREDENTIAL_RE.search(line)
                or "PRIVATE KEY-----" in line
                or _KEY_BODY_LINE_RE.search(line)
                or _QUOTED_FIELD_RE.search(line)
                or _LONG_NAME_CREDENTIAL_RE.search(line)
                or _OPTION_CREDENTIAL_RE.search(line)
                or _BARE_SCHEME_RE.search(line)
                or any(token_re.search(line) for token_re in _TOKEN_RES)
                or sources._contains_obvious_secret(line)
            ):
                line = "[line withheld: it looks like a credential]"
            lines.append(line)
        text = "\n".join(lines).strip()
        if text:
            parts.append(f"--- {stream} (end) ---\n{text}")
    tail = "\n".join(parts)
    return "" if sources._contains_obvious_secret(tail) else tail


def load_recipe(path: Path | str, repo_root: Path | str) -> dict[str, Any]:
    """Load operator-authored UTF-8 JSON from outside the target repository."""
    try:
        return _load_recipe(path, repo_root)
    except PreviewError as exc:
        raise RecipeError(str(exc)) from exc


def _load_recipe(path: Path | str, repo_root: Path | str) -> dict[str, Any]:
    try:
        recipe_path = Path(path).expanduser()
        if recipe_path.is_symlink():
            raise PreviewError("recipe path must not be a symlink")
        recipe_path = recipe_path.resolve(strict=True)
        root = Path(repo_root).expanduser().resolve(strict=True)
    except PreviewError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise PreviewError("recipe or repository path does not exist") from exc
    if not root.is_dir() or not recipe_path.is_file():
        raise PreviewError("repo_root must be a directory and recipe path must be a file")
    try:
        recipe_path.relative_to(root)
    except ValueError:
        pass
    else:
        raise PreviewError("operator recipe must be outside the target repository")
    main_root = storage.other_main_worktree(root)
    if main_root is not None and recipe_path.is_relative_to(main_root):
        raise PreviewError("operator recipe must be outside the target repository")
    try:
        with recipe_path.open("rb") as source:
            raw = source.read(MAX_RECIPE_BYTES + 1)
    except OSError as exc:
        raise PreviewError("recipe file could not be read") from exc
    if len(raw) > MAX_RECIPE_BYTES:
        raise PreviewError("recipe file exceeds the size limit")
    try:
        parsed = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_pairs_no_duplicates)
    except (ValueError, RecursionError) as exc:  # Also integers too long and nesting too deep to parse.
        raise PreviewError("recipe must be valid UTF-8 JSON with no duplicate keys") from exc
    return normalize_recipe(parsed)


def _snapshot_path(snapshot: Path | str) -> Path:
    try:
        candidate = Path(snapshot).expanduser()
        if candidate.is_symlink():
            raise PreviewError("snapshot root must not be a symlink")
        root = candidate.resolve(strict=True)
    except PreviewError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise PreviewError("snapshot directory does not exist") from exc
    if not root.is_dir() or "," in str(root) or any(ord(c) < 0x20 for c in str(root)):
        raise PreviewError("snapshot must be a directory with a Docker-safe path")

    file_count = 0
    byte_count = 0
    entry_count = 0
    try:
        def walk_error(_error: OSError) -> None:
            raise PreviewError("snapshot could not be inspected safely")

        for base, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
            for name in directories:
                path = Path(base) / name
                mode = path.lstat().st_mode
                if not stat.S_ISDIR(mode):
                    raise PreviewError("snapshot must not contain symlinked or special directories")
                if name.casefold() == ".git":
                    raise PreviewError("snapshot must not include Git metadata")
                entry_count += 1
                if entry_count > MAX_SNAPSHOT_FILES:
                    raise PreviewError("snapshot exceeds preview size limits")
                if len(str(path.relative_to(root)).encode("utf-8")) > MAX_REQUEST_PATH_LENGTH:
                    raise PreviewError("snapshot path exceeds preview path limits")
            for name in files:
                if name.casefold() == ".git":
                    raise PreviewError("snapshot must not include Git metadata")
                path = Path(base) / name
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise PreviewError("snapshot must not contain symlinked or special files")
                if info.st_nlink > 1:
                    raise PreviewError("snapshot must not contain files with hard links")
                file_count += 1
                entry_count += 1
                byte_count += info.st_size
                if entry_count > MAX_SNAPSHOT_FILES or byte_count > MAX_SNAPSHOT_BYTES:
                    raise PreviewError("snapshot exceeds preview size limits")
                if len(str(path.relative_to(root)).encode("utf-8")) > MAX_REQUEST_PATH_LENGTH:
                    raise PreviewError("snapshot path exceeds preview path limits")
    except PreviewError:
        raise
    except OSError as exc:
        raise PreviewError("snapshot could not be inspected safely") from exc
    return root


def _docker_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for key in tuple(environment):
        if key.startswith("DOCKER_") and key != "DOCKER_CONFIG":
            environment.pop(key, None)
    return environment


def _signal_group(process: subprocess.Popen[bytes], number: int) -> None:
    try:
        os.killpg(process.pid, number)
    except OSError:
        try:
            process.send_signal(number)
        except OSError:
            pass


class _DeferredTermination:
    """Hold back a default-fatal SIGTERM or SIGHUP until the container is removed.

    The handler only records the signal. An exception raised by it could land
    after the container started and before the code that removes it applies.
    A handler installed by the host process is left alone, except the one of
    codekb_draft.Interrupts, which stands for the default action.
    """

    def __init__(self) -> None:
        self.number: int | None = None
        self._installed: list[tuple[int, Any]] = []

    def _record(self, number: int, _frame: Any) -> None:
        if self.number is None:
            self.number = number

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        for name in ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is None:
                continue
            handler = signal.getsignal(number)
            outer = _outer_interrupts(handler)
            if handler is signal.SIG_DFL or outer is not None and outer.ends_the_process(number):
                self._installed.append((number, handler))
                signal.signal(number, self._record)

    def restore(self) -> None:
        while self._installed:
            number, handler = self._installed.pop()
            outer = _outer_interrupts(handler)
            if outer is not None and self.number is not None and outer.stopped is None:
                # The caller raises this. Until the attempt is saved, later signals stay without effect.
                outer.stopped = SystemExit(128 + self.number)
            signal.signal(number, handler)


def _outer_interrupts(handler: Any) -> codekb_draft.Interrupts | None:
    owner = getattr(handler, "__self__", None)
    return owner if isinstance(owner, codekb_draft.Interrupts) else None


_TERMINATION: ContextVar[_DeferredTermination | None] = ContextVar("factory_preview_termination", default=None)


def exit_if_terminated() -> None:
    """Leave the preview at a safe point after Factory was told to terminate."""
    termination = _TERMINATION.get()
    if termination is not None and termination.number is not None:
        raise SystemExit(128 + termination.number)


def _terminate_process(process: subprocess.Popen[bytes]) -> None:
    """Stop the command and every child that is still in its process group."""
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    # The command may have exited before a child that ignores SIGTERM.
    _signal_group(process, signal.SIGKILL)
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


def _bounded_process(
    command: list[str],
    *,
    timeout: float,
    output_limit: int = MAX_EVIDENCE_BYTES,
    environment: dict[str, str] | None = None,
    input_data: bytes | None = None,
    keep_tail: bool = False,
) -> dict[str, Any]:
    """Run a vector command while continuously draining bounded captured output.

    ``keep_tail`` keeps the last ``output_limit`` bytes instead of the first.
    """
    if input_data is not None and (not isinstance(input_data, bytes) or len(input_data) > 64 * 1024):
        raise PreviewError("local preview input exceeds its byte limit")
    exit_if_terminated()
    stop = STOP_REQUESTED.get()
    if stop is not None and stop.is_set():
        raise PreviewStoppedError("local preview command was not started because the stage lost its ownership", started=False)
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise PreviewError("local preview command could not be started") from exc

    captured = {"stdout": bytearray(), "stderr": bytearray()}
    totals = {"stdout": 0, "stderr": 0}
    truncated = {"stdout": False, "stderr": False}
    selector = selectors.DefaultSelector()
    assert process.stdout is not None and process.stderr is not None
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    input_thread: threading.Thread | None = None
    if input_data is not None:
        assert process.stdin is not None

        def send_input() -> None:
            try:
                process.stdin.write(input_data)
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        input_thread = threading.Thread(target=send_input, name="factory-preview-input", daemon=True)
    deadline = started + timeout
    timed_out = False
    stopped = False
    drain_deadline: float | None = None
    input_thread_started = False
    try:
        if input_thread is not None:
            input_thread.start()
            input_thread_started = True
        while selector.get_map() or process.poll() is None:
            exit_if_terminated()
            remaining = deadline - time.monotonic()
            if drain_deadline is None:
                stopped = stop is not None and stop.is_set()
                timed_out = not stopped and remaining <= 0
                if stopped or timed_out:
                    _terminate_process(process)
                    drain_deadline = time.monotonic() + _STOPPED_DRAIN_SECONDS
            elif time.monotonic() >= drain_deadline:
                # A child outside the process group can still hold the pipes.
                break
            ending = drain_deadline is not None
            if selector.get_map():
                events = selector.select(0.1 if ending else max(0.001, min(0.1, remaining)))
            else:
                time.sleep(0.05 if ending else max(0.001, min(0.05, remaining)))
                events = []
            for key, _mask in events:
                name = key.data
                try:
                    chunk = os.read(key.fd, 8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                totals[name] += len(chunk)
                if keep_tail:
                    captured[name].extend(chunk)
                    if len(captured[name]) > output_limit:
                        del captured[name][:-output_limit]
                        truncated[name] = True
                    continue
                room = max(0, output_limit - len(captured[name]))
                if room:
                    captured[name].extend(chunk[:room])
                if len(chunk) > room:
                    truncated[name] = True
        if drain_deadline is None:
            process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except BaseException:
        _terminate_process(process)
        raise
    finally:
        selector.close()
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except OSError:
                pass
        if input_thread_started:
            assert input_thread is not None
            input_thread.join(timeout=0.2)
        # Closing would wait for a writer that a leftover child still blocks.
        if process.stdin is not None and not (input_thread_started and input_thread.is_alive()):
            try:
                process.stdin.close()
            except OSError:
                pass
    if stopped:
        raise PreviewStoppedError("local preview command was stopped because the stage lost its ownership", started=True)

    def decode(name: str) -> str:
        return bytes(captured[name]).decode("utf-8", "replace")

    return {
        "returncode": process.returncode,
        "timed_out": timed_out,
        "stdout": decode("stdout"),
        "stderr": decode("stderr"),
        "stdout_bytes": totals["stdout"],
        "stderr_bytes": totals["stderr"],
        "stdout_truncated": truncated["stdout"],
        "stderr_truncated": truncated["stderr"],
        "duration_seconds": round(time.monotonic() - started, 3),
    }


def _local_socket(endpoint: str) -> Path:
    try:
        parts = urlsplit(endpoint)
        if parts.scheme != "unix" or parts.netloc or parts.query or parts.fragment:
            raise PreviewError("Docker context must use a local Unix socket")
        raw_path = unquote(parts.path)
        socket_path = Path(raw_path)
        if not socket_path.is_absolute():
            raise PreviewError("Docker Unix socket path must be absolute")
        resolved = socket_path.resolve(strict=True)
        if not resolved.is_socket():
            raise PreviewError("Docker context endpoint is not a local socket")
        return resolved
    except PreviewError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise PreviewError("Docker context endpoint is not a valid local socket") from exc


def _validate_image_config(config: Any) -> None:
    """Reject extra volumes and credential-like defaults in local image metadata.

    This metadata check does not inspect image layers. Recipe authors must select
    a trusted local image; the preview runtime never imports host credentials.
    """
    if not isinstance(config, dict):
        raise PreviewError("local image configuration is invalid")
    volumes = config.get("Volumes")
    if volumes not in (None, {}) and volumes != []:
        raise PreviewError("local preview image must not declare persistent volumes")
    environment = config.get("Env") or []
    if not isinstance(environment, list):
        raise PreviewError("local image environment configuration is invalid")
    for item in environment:
        if not isinstance(item, str) or "=" not in item:
            raise PreviewError("local image environment configuration is invalid")
        name, _separator, _value = item.partition("=")
        if (
            _SECRET_ENV_NAME_RE.search(name)
            or _URL_CREDENTIAL_RE.search(item)
            or _PRIVATE_KEY_RE.search(item)
            or _SECRET_ASSIGNMENT_RE.search(item)
            or _AUTH_CREDENTIAL_RE.search(item)
            or any(token_re.search(item) for token_re in _TOKEN_RES)
        ):
            raise PreviewError("local preview image contains credential-like environment data")


def _check_local_docker(environment: dict[str, str]) -> tuple[str, str, dict[str, str]]:
    context_result = _bounded_process(
        ["docker", "context", "show"], timeout=_DOCKER_TIMEOUT, environment=environment
    )
    if context_result["timed_out"] or context_result["returncode"] != 0:
        raise PreviewError("Docker context could not be inspected")
    context = context_result["stdout"].strip()
    if not _CONTEXT_NAME_RE.fullmatch(context):
        raise PreviewError("Docker returned an invalid context name")
    endpoint_result = _bounded_process(
        ["docker", "context", "inspect", context, "--format", _CONTEXT_ENDPOINT_FORMAT],
        timeout=_DOCKER_TIMEOUT,
        environment=environment,
    )
    if endpoint_result["timed_out"] or endpoint_result["returncode"] != 0:
        raise PreviewError("Docker context endpoint could not be inspected")
    socket_path = _local_socket(endpoint_result["stdout"].strip())
    endpoint = f"unix://{socket_path}"
    docker = ["docker", "--host", endpoint]
    server_result = _bounded_process(
        [*docker, "version", "--format", "{{.Server.Os}}"],
        timeout=_DOCKER_TIMEOUT,
        environment=environment,
    )
    if server_result["timed_out"] or server_result["returncode"] != 0:
        raise PreviewError("local Docker Engine is unavailable")
    if server_result["stdout"].strip() != "linux":
        raise PreviewError("preview requires a local Linux Docker Engine")
    return context, endpoint, environment


# Each probe ends itself at its limit: stopping the Docker CLI would leave it
# running in the container next to the checks.
_HEALTH_PROBE = r"""
import http.client, signal, sys
signal.alarm(int(sys.argv[3]))
port = int(sys.argv[1])
path = sys.argv[2]
connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
try:
    connection.request("GET", path, headers={"Host": "127.0.0.1"})
    response = connection.getresponse()
    print(response.status)
finally:
    connection.close()
"""

_PROXY_REQUEST = r"""
import base64, http.client, json, signal, sys
signal.alarm(int(sys.argv[4]))
port = int(sys.argv[1])
method = sys.argv[2]
path = sys.argv[3]
connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
try:
    connection.request(method, path, headers={"Host": "127.0.0.1"})
    response = connection.getresponse()
    status = response.status
    if 300 <= status < 400:
        body = b"Preview redirects are not forwarded."
        status = 502
        content_type = "text/plain; charset=utf-8"
    else:
        body = b"" if method == "HEAD" else response.read(1048577)
        content_type = response.getheader("Content-Type", "application/octet-stream")
        if len(body) > 1048576:
            body = b"Preview response exceeds the size limit."
            status = 502
            content_type = "text/plain; charset=utf-8"
    print(json.dumps({"status": status, "content_type": content_type, "body": base64.b64encode(body).decode("ascii")}, separators=(",", ":")))
finally:
    connection.close()
"""


class _LoopbackProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FactoryPreview"
    sys_version = ""

    def log_message(self, _format: str, *_args: Any) -> None:
        # Request paths can contain user data; do not write them to host logs.
        return

    def do_GET(self) -> None:
        self._forward("GET")

    def do_HEAD(self) -> None:
        self._forward("HEAD")

    def _send_error(self, status: int, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _forward(self, method: str) -> None:
        host_values = self.headers.get_all("Host", [])
        expected_host = f"127.0.0.1:{self.server.server_port}"
        if len(host_values) != 1 or host_values[0] != expected_host:
            self._send_error(400, "Invalid preview host.")
            return
        target = self.path
        if (
            len(target) > MAX_REQUEST_PATH_LENGTH
            or not target.startswith("/")
            or target.startswith("//")
            or "\\" in target
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in target)
        ):
            self._send_error(400, "Invalid preview path.")
            return
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            self._send_error(400, "Invalid preview path.")
            return
        deployment = self.server.deployment  # type: ignore[attr-defined]
        try:
            response = deployment._request_preview(method, target)
        except PreviewError:
            self._send_error(502, "Preview request failed.")
            return
        status = response["status"]
        body = response["body"]
        content_type = response["content_type"]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if method != "HEAD" and body:
            self.wfile.write(body)


_CSP = (
    "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' blob:; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; "
    "media-src 'self' data: blob:; connect-src 'self'; frame-src 'self'; "
    "form-action 'self'; base-uri 'self'; object-src 'none'"
)


class PreviewDeployment:
    """A scoped Docker preview with unconditional stop/remove cleanup."""

    # ``docker run`` was cut short, so its container may still appear.
    _start_unconfirmed = False
    # A check passed its time limit. Stopping the Docker CLI does not stop the
    # process inside the container, so the container must not be used again.
    _runaway_check = False
    _termination: _DeferredTermination | None = None

    def __init__(
        self,
        snapshot: Path | str,
        recipe: dict[str, Any],
        *,
        holdout_snapshot: Path | str | None = None,
        run_id: str | None = None,
        ttl_seconds: int | None = None,
    ):
        self.snapshot = _snapshot_path(snapshot)
        self.holdout_snapshot = (
            None if holdout_snapshot is None else _snapshot_path(holdout_snapshot)
        )
        if self.holdout_snapshot is not None and (
            self.holdout_snapshot == self.snapshot
            or self.holdout_snapshot in self.snapshot.parents
            or self.snapshot in self.holdout_snapshot.parents
        ):
            raise PreviewError("operator scenario mount must be separate from the candidate snapshot")
        self.recipe = normalize_recipe(recipe)
        if run_id is not None and (
            not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None
        ):
            raise PreviewError("preview owner run ID is invalid")
        if ttl_seconds is not None and (
            type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_SERVE_TTL_SECONDS
        ):
            raise PreviewError("preview TTL must be from 1 through 86400 seconds")
        self.run_id = run_id
        self.ttl_seconds = ttl_seconds
        self.expires_at = (
            int(time.time()) + ttl_seconds if ttl_seconds is not None else None
        )
        self.context: str | None = None
        self._docker_host: str | None = None
        self.container_name = self._new_container_name()
        self.container_id: str | None = None
        self.image_id: str | None = None
        self.health: dict[str, Any] = {
            "status": "pending",
            "image": self.recipe["image"],
            "image_id": None,
            "docker_context": None,
            "docker_endpoint": "local_unix_socket",
            "port": self.recipe["port"],
            "path": self.recipe["health_path"],
            "url": f"http://127.0.0.1:{self.recipe['port']}{self.recipe['health_path']}",
            "http_status": None,
        }
        self._environment: dict[str, str] | None = None
        self._proxy: _LoopbackProxy | None = None
        self._proxy_thread: threading.Thread | None = None
        self._closed = False
        self._start_attempted = False
        self.cleanup_status: dict[str, Any] = {"status": "not_started"}

    def __enter__(self) -> "PreviewDeployment":
        if _TERMINATION.get() is None:
            self._termination = _DeferredTermination()
            _TERMINATION.set(self._termination)
            self._termination.install()
        try:
            environment = _docker_environment()
            self.context, self._docker_host, self._environment = _check_local_docker(environment)
            self.health["docker_context"] = self.context
            image_result = self._docker(
                "image",
                "inspect",
                self.recipe["image"],
                "--format",
                _IMAGE_INSPECT_FORMAT,
            )
            image_id = image_result["stdout"].strip()
            if image_result["timed_out"] or image_result["returncode"] != 0 or not _IMAGE_ID_RE.fullmatch(image_id):
                raise PreviewError("recipe image is not available locally as an immutable image")
            self.image_id = image_id
            self.health["image_id"] = image_id
            config_result = self._docker(
                "image",
                "inspect",
                image_id,
                "--format",
                "{{json .Config}}",
                output_limit=64 * 1024,
            )
            if (
                config_result["timed_out"]
                or config_result["returncode"] != 0
                or config_result["stdout_truncated"]
            ):
                raise PreviewError("local image configuration could not be inspected safely")
            try:
                image_config = json.loads(config_result["stdout"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise PreviewError("local image configuration is invalid") from exc
            _validate_image_config(image_config)
            self._launch()
            return self
        except BaseException as exc:
            failure = self._close_and_restore(raise_on_failure=False)
            if failure is not None:
                raise failure from exc
            if self.cleanup_status.get("status") not in {"removed", "not_started"}:
                if not isinstance(exc, Exception):
                    self._note_leftover(exc)
                    raise
                error = PreviewError("preview startup failed and container cleanup could not be confirmed")
                self._note_leftover(error)
                raise error from exc
            raise

    def _launch(self) -> None:
        self._start_container()
        self._wait_healthy()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        failure = self._close_and_restore(raise_on_failure=exc_type is None)
        if failure is not None:
            raise failure from exc
        if exc is not None and self.cleanup_status.get("status") not in {"removed", "not_started"}:
            self._note_leftover(exc)
        return False

    def _close_and_restore(self, *, raise_on_failure: bool) -> BaseException | None:
        """Clean up, give the signals back, and return what must be raised now.

        A termination signal that arrived meanwhile comes before any other error.
        """
        failure: BaseException | None = None
        try:
            self.close(raise_on_failure=raise_on_failure)
        except BaseException as error:  # Ctrl-C can interrupt the cleanup itself.
            failure = error
        termination, self._termination = self._termination, None
        if termination is not None:
            termination.restore()
            _TERMINATION.set(None)
            if termination.number is not None:
                failure = SystemExit(128 + termination.number)
        if failure is not None and self.cleanup_status.get("status") not in {"removed", "not_started"}:
            self._note_leftover(failure)
        return failure

    def _new_container_name(self) -> str:
        owner_suffix = f"-{self.run_id}" if self.run_id is not None else ""
        return f"factory-preview{owner_suffix}-{uuid.uuid4().hex}"

    def _note_leftover(self, error: BaseException) -> None:
        """Let the CLI name a container that may still exist, whatever error it reports."""
        if hasattr(error, "preview_leftover"):
            return
        error.add_note("Preview container cleanup could not be confirmed.")
        error.preview_leftover = {  # type: ignore[attr-defined]
            "container": self.container_name,
            "status": self.cleanup_status.get("status"),
        }

    def _exec_check(self, *args: str, **options: Any) -> dict[str, Any]:
        result = self._docker("exec", *args, **options)
        if result.get("timed_out"):
            self._runaway_check = True
        return result

    def _ensure_clean_container(self) -> None:
        """Replace the container when an earlier check may still run inside it."""
        if not self._runaway_check:
            return
        self._remove_container()
        if self.cleanup_status.get("status") != "removed":
            raise PreviewError("preview container with a timed-out check could not be removed")
        self.container_name = self._new_container_name()
        self._start_container()
        self._wait_healthy()
        self._runaway_check = False

    def _docker(
        self,
        *args: str,
        timeout: float = _DOCKER_TIMEOUT,
        output_limit: int = MAX_EVIDENCE_BYTES,
        input_data: bytes | None = None,
        keep_tail: bool = False,
    ) -> dict[str, Any]:
        if self.context is None or self._docker_host is None or self._environment is None:
            raise PreviewError("preview Docker context is not initialized")
        return _bounded_process(
            ["docker", "--host", self._docker_host, *args],
            timeout=timeout,
            output_limit=output_limit,
            environment=self._environment,
            input_data=input_data,
            **({"keep_tail": True} if keep_tail else {}),
        )

    def _isolation_arguments(self) -> list[str]:
        """The isolation and resource limits of every container that runs candidate code."""
        limits = self.recipe.get("sandbox") or {
            key: default for key, (default, _maximum) in SANDBOX_LIMITS.items()
        }
        return [
            "--rm",
            "--pull=never",
            f"--name={self.container_name}",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user=65534:65534",
            f"--memory={limits['memory_mb']}m",
            f"--memory-swap={limits['memory_mb']}m",
            f"--cpus={limits['cpus']}",
            f"--pids-limit={limits['pids']}",
            "--ulimit=nofile=256:256",
            f"--tmpfs=/tmp:rw,nosuid,nodev,noexec,size={limits['tmpfs_mb']}m,mode=1777",
            "--log-driver=none",
        ]

    def _start_container(self) -> None:
        assert self.image_id is not None
        exit_if_terminated()  # Nothing to look for when the start never began.
        if "," in str(self.snapshot):
            raise PreviewError("snapshot path cannot be represented safely as a Docker mount")
        mount = f"type=bind,src={self.snapshot},dst=/workspace,readonly,bind-propagation=rprivate"
        mounts = ["--mount", mount]
        if self.holdout_snapshot is not None:
            holdout_mount = (
                f"type=bind,src={self.holdout_snapshot},dst=/factory-holdout,"
                "readonly,bind-propagation=rprivate"
            )
            mounts.extend(["--mount", holdout_mount])
        self._start_attempted = True
        workdir, process, options = self._container_process()
        command = [
            "run",
            "--detach",
            *self._isolation_arguments(),
            *options,
            f"--workdir={workdir}",
            *mounts,
            "--env=HOME=/tmp",
            "--env=PYTHONDONTWRITEBYTECODE=1",
            f"--entrypoint={process[0]}",
        ]
        if self.run_id is not None:
            command.extend(["--label", f"dark-factory.run_id={self.run_id}"])
            if self.expires_at is not None:
                command.extend(
                    ["--label", f"dark-factory.expires_at={self.expires_at}"]
                )
        command.extend([self.image_id, *process[1:]])
        self._start_unconfirmed = True
        try:
            result = self._docker(*command, timeout=60.0)
        except PreviewError as exc:
            self._start_unconfirmed = isinstance(exc, PreviewStoppedError) and exc.started
            raise
        container_id = result["stdout"].strip()
        started = (
            not result["timed_out"]
            and result["returncode"] == 0
            and re.fullmatch(r"[0-9a-f]{12,64}", container_id) is not None
        )
        # Only an answer from the Engine settles a failed start. A client that
        # was killed or lost its connection says nothing about the container.
        refused = (
            not result["timed_out"]
            and result["returncode"] in {125, 126, 127}
            and "Error response from daemon" in result.get("stderr", "")
        )
        self._start_unconfirmed = not started and not refused
        if not started:
            raise PreviewError("Docker preview container could not be started")
        self.container_id = container_id

    def _container_process(self) -> tuple[str, list[str], list[str]]:
        """Return the working directory, the command and the extra options of the container."""
        return "/workspace", self.recipe["argv"], []

    def _wait_healthy(self) -> None:
        assert self.container_id is not None
        deadline = time.monotonic() + HEALTH_TIMEOUT
        last_status: int | None = None
        while time.monotonic() < deadline:
            remaining = max(1.0, min(6.0, deadline - time.monotonic()))
            try:
                result = self._docker(
                    "exec",
                    self.container_id,
                    "python3",
                    "-I",
                    "-c",
                    _HEALTH_PROBE,
                    str(self.recipe["port"]),
                    self.recipe["health_path"],
                    str(math.ceil(remaining)),
                    timeout=remaining,
                )
                status_text = result["stdout"].strip()
                if not result["timed_out"] and result["returncode"] == 0 and re.fullmatch(r"[1-5][0-9]{2}", status_text):
                    last_status = int(status_text)
                    if 200 <= last_status < 300:
                        self.health.update({"status": "healthy", "http_status": last_status})
                        return
            except PreviewStoppedError:
                raise
            except PreviewError:
                pass
            time.sleep(0.25)
        self.health.update({"status": "failed", "http_status": last_status})
        raise PreviewError("preview container did not pass its local HTTP health check")

    def _request_preview(self, method: str, path: str) -> dict[str, Any]:
        if self._closed or self.container_id is None:
            raise PreviewError("preview deployment is not running")
        result = self._docker(
            "exec",
            self.container_id,
            "python3",
            "-I",
            "-c",
            _PROXY_REQUEST,
            str(self.recipe["port"]),
            method,
            path,
            "8",
            timeout=8.0,
            output_limit=MAX_PROXY_OUTPUT_BYTES,
        )
        if result["timed_out"] or result["returncode"] != 0:
            raise PreviewError("preview request could not be completed")
        try:
            payload = json.loads(result["stdout"])
            status = payload["status"]
            content_type = payload["content_type"]
            body = base64.b64decode(payload["body"], validate=True)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise PreviewError("preview returned an invalid proxy response") from exc
        if (
            isinstance(status, bool)
            or not isinstance(status, int)
            or not 100 <= status <= 599
            or not isinstance(content_type, str)
            or len(content_type) > 256
            or any(ord(char) < 0x20 or ord(char) > 0x7E for char in content_type)
            or len(body) > MAX_PROXY_BODY_BYTES
        ):
            raise PreviewError("preview returned an invalid proxy response")
        return {"status": status, "content_type": content_type, "body": body}

    def run_checks(self) -> list[dict[str, Any]]:
        """Run recipe checks in order and return bounded evidence for every check."""
        return self._run_checks(self.recipe["checks"])

    def run_regression_checks(self, check_ids: list[str]) -> list[dict[str, Any]]:
        """Rerun only frozen operator acceptance checks selected by their IDs."""
        if (
            not isinstance(check_ids, list)
            or len(check_ids) > MAX_CHECKS
            or any(
                not isinstance(identifier, str)
                or not _CHECK_ID_RE.fullmatch(identifier)
                for identifier in check_ids
            )
            or len(check_ids) != len(set(check_ids))
        ):
            raise PreviewError("regression check IDs are invalid")
        by_id = {item["id"]: item for item in self.recipe["checks"]}
        selected: list[dict[str, Any]] = []
        for identifier in check_ids:
            check = by_id.get(identifier)
            if (
                check is None
                or check.get("category") != "acceptance"
                or not isinstance(check.get("regression_paths"), list)
                or not check["regression_paths"]
            ):
                raise PreviewError("regression check ID is not mapped by the pinned acceptance recipe")
            selected.append(check)
        return self._run_checks(selected)

    def _run_checks(self, checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Run an explicit selection of checks from the normalized operator recipe."""
        if self._closed or self.container_id is None:
            raise PreviewError("preview deployment is not running")
        evidence: list[dict[str, Any]] = []
        for check in checks:
            self._ensure_clean_container()
            command = [
                "--workdir",
                "/workspace",
                self.container_id,
                *check["argv"],
            ]
            started = time.monotonic()
            try:
                result = self._exec_check(
                    *command,
                    timeout=check["timeout_seconds"],
                    output_limit=MAX_EVIDENCE_BYTES,
                )
            except PreviewStoppedError:
                raise
            except PreviewError:
                result = {
                    "returncode": None,
                    "timed_out": False,
                    "stdout": "",
                    "stderr": "",
                    "stdout_bytes": 0,
                    "stderr_bytes": 0,
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            return_code = result.get("returncode")
            timed_out = result.get("timed_out")
            passed = type(return_code) is int and return_code == 0 and timed_out is False
            check_result = {
                "id": check["id"],
                "category": check["category"],
                "description": check["description"],
                "argv": list(check["argv"]),
                "passed": passed,
            }
            check_result.update(
                safe_check_metadata(
                    {
                        "exit_code": return_code,
                        "timed_out": timed_out,
                        "duration_seconds": result.get("duration_seconds"),
                        "stdout_bytes": result.get("stdout_bytes"),
                        "stderr_bytes": result.get("stderr_bytes"),
                        "stdout_truncated": result.get("stdout_truncated"),
                        "stderr_truncated": result.get("stderr_truncated"),
                    }
                )
            )
            condition_ids = [item["id"] for item in conditions.of_check(check)]
            if condition_ids:
                output = _validated_check_output(result)
                check_result["condition_observations"] = conditions.observe(
                    result, None if output is None else output[0], condition_ids
                )
                if output is not None:
                    remaining = conditions.without_observations(output[0], condition_ids)
                    result = dict(result, stdout=remaining, stdout_bytes=len(remaining.encode("utf-8")))
            if not passed:
                check_result.update(
                    _failed_check_diagnostic(result, check.get("diagnostic_ids"))
                )
            evidence.append(check_result)
        return evidence

    def run_business_rule_observer(
        self, check_id: str, cases: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Feed structured single-event cases to one frozen recipe acceptance check.

        The configured recipe-pinned `python3 -I -c` argv is executed unchanged
        in the existing isolated container. Input contains IDs, amounts, and
        an operator-pinned per-case ledger seed; no shell is generated and no
        expected outcomes are passed to the check. A candidate snapshot path cannot
        supply or replace the observer code.
        """
        from .business_rules import (
            MAX_INITIAL_LEDGER_ENTRIES, MAX_MINOR_UNITS,
            MAX_OBSERVER_CASES, MAX_OBSERVER_OUTPUT_BYTES,
        )

        if self._closed or self.container_id is None:
            raise PreviewError("preview deployment is not running")
        if (
            not isinstance(check_id, str) or not isinstance(cases, list)
            or not 1 <= len(cases) <= MAX_OBSERVER_CASES
        ):
            raise PreviewError("business rule observer identity or case count is invalid")
        configured = [item for item in self.recipe["checks"] if item["id"] == check_id]
        if len(configured) != 1 or configured[0]["category"] != "acceptance":
            raise PreviewError("business rule observer must use one configured acceptance check")
        argv = configured[0]["argv"]
        if len(argv) != 4 or argv[:3] != ["python3", "-I", "-c"] or not argv[3]:
            raise PreviewError("business rule observer must use the recipe-pinned python3 -I -c adapter")
        normalized_cases: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in cases:
            if (
                not isinstance(item, dict)
                or set(item) not in (
                    {"case_id", "amount_minor"},
                    {"case_id", "amount_minor", "initial_ledger"},
                )
                or not isinstance(item.get("case_id"), str)
                or re.fullmatch(r"[a-z][a-z0-9_]{0,31}", item["case_id"]) is None
                or item["case_id"] in seen
                or type(item.get("amount_minor")) is not int
                or not -1 <= item["amount_minor"] <= MAX_MINOR_UNITS + 1
            ):
                raise PreviewError("business rule observer case input is invalid")
            initial_ledger = item.get("initial_ledger", [])
            if (
                not isinstance(initial_ledger, list)
                or len(initial_ledger) > MAX_INITIAL_LEDGER_ENTRIES
                or any(type(value) is not int or not 0 <= value <= MAX_MINOR_UNITS for value in initial_ledger)
                or sum(initial_ledger) > MAX_MINOR_UNITS
            ):
                raise PreviewError("business rule observer initial ledger is invalid")
            seen.add(item["case_id"])
            normalized_cases.append({
                "case_id": item["case_id"],
                "amount_minor": item["amount_minor"],
                "initial_ledger": list(initial_ledger),
            })
        payload = json.dumps(
            {"schema_version": 1, "cases": normalized_cases},
            allow_nan=False, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        ).encode("ascii", "strict")
        if len(payload) > 4_096:
            raise PreviewError("business rule observer input exceeds its byte limit")
        self._ensure_clean_container()
        command = [
            "-i", "--workdir", "/workspace", self.container_id,
            *configured[0]["argv"],
        ]
        result = self._exec_check(
            *command,
            timeout=configured[0]["timeout_seconds"],
            output_limit=MAX_OBSERVER_OUTPUT_BYTES,
            input_data=payload,
        )
        return {
            "returncode": result.get("returncode"),
            "timed_out": result.get("timed_out"),
            "stdout": result.get("stdout", ""),
            "stdout_truncated": result.get("stdout_truncated"),
        }

    def run_holdout_checks(self, checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Run externally pinned Python checks from their separate read-only mount."""
        if self._closed or self.container_id is None or self.holdout_snapshot is None:
            raise PreviewError("operator scenario is not mounted in this preview")
        if not isinstance(checks, list) or not checks or len(checks) > MAX_CHECKS:
            raise PreviewError("operator scenario checks are invalid")
        evidence: list[dict[str, Any]] = []
        seen: set[str] = set()
        for check in checks:
            if not isinstance(check, dict):
                raise PreviewError("operator scenario check is malformed")
            check = dict(check)
            expected = check.pop("independent_expectation", None)
            try:
                normalized = normalize_recipe(
                    {
                        **{key: value for key, value in self.recipe.items() if key != "repository_test"},
                        "checks": [check],
                    }
                )["checks"][0]
            except PreviewError as exc:
                raise PreviewError("operator scenario check identity is invalid") from exc
            identifier = normalized["id"]
            if identifier in seen:
                raise PreviewError("operator scenario check identity is invalid")
            argv = normalized["argv"]
            script_index = (
                2
                if len(argv) >= 3 and argv[:2] == ["python3", "-I"]
                else 1
                if len(argv) >= 2 and argv[0] in {"node", "sh", "bash", "ruby", "perl", "php", "lua"}
                else None
            )
            script = argv[script_index] if script_index is not None else None
            relative = (
                script.removeprefix("/factory-holdout/")
                if isinstance(script, str) and script.startswith("/factory-holdout/")
                else ""
            )
            if (
                not relative
                or not sources._safe_relative_path(relative)
                or not (self.holdout_snapshot / relative).is_file()
            ):
                raise PreviewError("operator scenario script is not present in its separate mount")
            seen.add(identifier)
            self._ensure_clean_container()
            command = [
                "--workdir",
                "/workspace",
                self.container_id,
                *normalized["argv"],
            ]
            started = time.monotonic()
            try:
                result = self._exec_check(
                    *command,
                    timeout=normalized["timeout_seconds"],
                    output_limit=MAX_EVIDENCE_BYTES,
                )
            except PreviewStoppedError:
                raise
            except PreviewError:
                result = {
                    "returncode": None,
                    "timed_out": False,
                    "stdout_bytes": 0,
                    "stderr_bytes": 0,
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            passed = (
                type(result.get("returncode")) is int
                and result["returncode"] == 0
                and result.get("timed_out") is False
            )
            item = {
                "id": identifier,
                "category": normalized["category"],
                "passed": passed,
            }
            if expected is not None:
                output = _validated_check_output(result)
                judged = expectations.judge(None if output is None else output[0], expected)
                item["independent_expectation"] = judged
                item["passed"] = passed and expectations.confirmed(judged)
            item.update(safe_check_metadata(result))
            evidence.append(item)
        return evidence

    def start_proxy(self, port: int = 0) -> str:
        """Start the local review proxy in the background and return its URL."""
        if self._closed or self.container_id is None:
            raise PreviewError("preview deployment is not running")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise PreviewError("host proxy port must be an integer from 0 to 65535")
        if self._proxy is not None:
            raise PreviewError("preview proxy is already running")
        try:
            server = _LoopbackProxy(("127.0.0.1", port), _ProxyHandler)
        except OSError as exc:
            raise PreviewError("local preview proxy could not bind its loopback port") from exc
        server.deployment = self  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, name="factory-preview-proxy", daemon=True)
        self._proxy = server
        self._proxy_thread = thread
        try:
            thread.start()
        except BaseException:
            self._proxy = None
            self._proxy_thread = None
            server.server_close()
            raise
        selected_port = server.server_address[1]
        return f"http://127.0.0.1:{selected_port}/"

    def stop_proxy(self) -> None:
        server = self._proxy
        thread = self._proxy_thread
        self._proxy = None
        self._proxy_thread = None
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def serve(
        self,
        port: int = 0,
        *,
        ttl_seconds: int | None = None,
    ) -> str:
        """Serve a loopback-only preview in the foreground until interrupted."""
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl is not None and (type(ttl) is not int or not 1 <= ttl <= MAX_SERVE_TTL_SECONDS):
            raise PreviewError("preview TTL must be from 1 through 86400 seconds")
        url = self.start_proxy(port)
        assert self._proxy_thread is not None
        print(f"Review URL: {url}", flush=True)
        deadline = None if ttl is None else time.monotonic() + ttl
        try:
            while self._proxy_thread.is_alive():
                exit_if_terminated()
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._proxy_thread.join(timeout=min(0.25, remaining))
                else:
                    self._proxy_thread.join(timeout=0.25)
        finally:
            self.stop_proxy()
        return url

    def close(self, *, raise_on_failure: bool = True) -> None:
        if self._closed and self.cleanup_status.get("status") in {"removed", "not_started"}:
            if raise_on_failure and self.cleanup_status.get("status") not in {"removed", "not_started"}:
                raise PreviewError("preview container cleanup could not be confirmed")
            return
        self._closed = True
        if self._start_attempted:
            self.cleanup_status = {"status": "unknown", "reason": "the cleanup did not finish"}
        self.stop_proxy()
        if not self._start_attempted:
            self.cleanup_status = {"status": "not_started"}
            return
        if self.context is None or self._docker_host is None or self._environment is None:
            self.cleanup_status = {"status": "unknown", "reason": "Docker context unavailable"}
            if raise_on_failure:
                raise PreviewError("preview container cleanup could not be confirmed")
            return
        self._remove_container()
        if raise_on_failure and self.cleanup_status.get("status") != "removed":
            error = PreviewError("preview container cleanup could not be confirmed")
            self._note_leftover(error)
            raise error

    def _remove_container(self) -> None:
        # The container belongs to this attempt alone, so it is removed even
        # after the stage lost its ownership or Factory was told to terminate.
        token = STOP_REQUESTED.set(None)
        termination = _TERMINATION.set(None)
        try:
            # Docker may still be creating a container whose client was stopped.
            # Until it has been seen once, an empty listing proves nothing.
            deadline = time.monotonic() + (_START_SETTLE_SECONDS if self._start_unconfirmed else 0.0)
            while True:
                self._try_remove_container()
                if self.cleanup_status["status"] == "removed" or time.monotonic() >= deadline:
                    return
                time.sleep(0.5)
        finally:
            _TERMINATION.reset(termination)
            STOP_REQUESTED.reset(token)

    def _try_remove_container(self) -> None:
        target = self.container_id or self.container_name
        stop_result: dict[str, Any] | None = None
        remove_result: dict[str, Any] | None = None
        try:
            stop_result = self._docker("stop", "--time=2", target, timeout=8.0)
        except PreviewError:
            pass
        try:
            remove_result = self._docker("rm", "--force", target, timeout=8.0)
        except PreviewError:
            pass
        present = self._container_present_after_removal()
        # Docker prints the name of a container that it stopped or removed.
        # Its exit code is not enough: a forced removal of nothing succeeds.
        if present or any(
            result is not None and result["returncode"] == 0 and target in result["stdout"].split()
            for result in (stop_result, remove_result)
        ):
            self._start_unconfirmed = False
        if present is False and self._start_unconfirmed:
            self.cleanup_status = {"status": "unknown", "reason": "an interrupted start may still create the container"}
        elif present is False:
            self.cleanup_status = {
                "status": "removed",
                "stop_exit_code": None if stop_result is None else stop_result["returncode"],
                "remove_exit_code": None if remove_result is None else remove_result["returncode"],
            }
            self.container_id = None
        else:
            self.cleanup_status = {
                "status": "failed" if present else "unknown",
                "reason": "container still exists" if present else "Docker removal state unavailable",
            }

    def _container_present_after_removal(self) -> bool | None:
        """Return False only after complete listings confirm absence within the deadline."""
        deadline = time.monotonic() + _REMOVE_SETTLE_SECONDS

        def listing(selector: str, template: str) -> list[str] | None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                state = self._docker(
                    "ps", "--all", "--no-trunc", "--filter", selector, "--format", template, timeout=remaining
                )
            except PreviewError:
                return None
            if (
                state["returncode"] != 0 or state.get("timed_out") or state.get("stdout_truncated")
                or time.monotonic() >= deadline
            ):
                return None
            return state["stdout"].splitlines()

        # With --rm, stop can succeed while Docker is still removing the
        # container. Poll only the original ID with the original name. Never
        # repeat stop/rm or follow a rename or a replacement during this wait.
        if self.container_id is not None:
            while True:
                rows = listing(f"id={self.container_id}", "{{.ID}} {{.Names}}")
                if rows is None:
                    return None
                if not rows:
                    break
                if rows != [f"{self.container_id} {self.container_name}"]:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0.2:
                    return True
                time.sleep(0.2)

        # Docker combines ID and name filters with AND. Check the name
        # independently to detect a replacement even after the ID disappears.
        names = listing(f"name={self.container_name}", "{{.Names}}")
        if names is None or any(
            self.container_name not in line or not re.fullmatch(r"/?[a-zA-Z0-9][a-zA-Z0-9_.-]*", line)
            for line in names
        ):
            return None
        return any(line.removeprefix("/") == self.container_name for line in names)


# Ends by itself, so that a container whose removal failed does not stay.
_WAIT_PROGRAM = (
    "import signal,sys,time; signal.signal(signal.SIGTERM, lambda *a: sys.exit(0)); "
    "time.sleep(int(sys.argv[1]))"
)


class CheckDeployment(PreviewDeployment):
    """The preview isolation around a container that only waits: the recipe's application never starts."""

    def _container_process(self) -> tuple[str, list[str], list[str]]:
        # Not /workspace: the waiting process must not import anything of the snapshot.
        assert self.ttl_seconds is not None
        return "/tmp", ["python3", "-I", "-c", _WAIT_PROGRAM, str(self.ttl_seconds)], ["--no-healthcheck"]

    def _wait_healthy(self) -> None:
        if not self.alive():
            raise PreviewError("check container did not start")

    def alive(self) -> bool:
        """Tell whether a command still runs in the container, apart from any check."""
        if self.container_id is None:
            return False
        try:
            result = self._docker("exec", self.container_id, "python3", "-I", "-c", "pass")
        except PreviewStoppedError:
            raise
        except PreviewError:
            return False
        return result["returncode"] == 0 and not result["timed_out"]

    def run_command(self, argv: list[str], *, timeout: float, output_limit: int) -> dict[str, Any]:
        """Run one recipe check and return its raw bounded result, which the caller must not store."""
        if self._closed or self.container_id is None:
            raise PreviewError("preview deployment is not running")
        self._ensure_clean_container()
        return self._exec_check(
            "--workdir", "/workspace", self.container_id, *argv, timeout=timeout, output_limit=output_limit
        )


def deployment(
    snapshot: Path | str,
    recipe: dict[str, Any],
    *,
    holdout_snapshot: Path | str | None = None,
    run_id: str | None = None,
    ttl_seconds: int | None = None,
) -> PreviewDeployment:
    """Construct a context-managed Docker preview deployment."""
    return PreviewDeployment(
        snapshot,
        recipe,
        holdout_snapshot=holdout_snapshot,
        run_id=run_id,
        ttl_seconds=ttl_seconds,
    )


# Static checks of a --workspace run on a candidate that is not reviewed yet.
# Captured and screened per stream of one check.
MAX_CHECK_CAPTURE_BYTES = 64 * 1024
# Sent to the worker per stream of one check, and for one run in all.
MAX_CHECK_STREAM_BYTES = 4_000
MAX_CHECK_FEEDBACK_JSON_BYTES = 16_000
# Saved instead of the summary of any proposal made after the worker was shown check output.
REVISED_SUMMARY = (
    "Revised after static check output was given to the implement worker. The worker's summary is not saved."
)
# Matches all that _URL_CREDENTIAL_RE matches, in linear time: a crafted output must not stall the screening.
_URL_USERINFO_RE = re.compile(r"://[^/@\s]*@")
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")
# Docker or the shell could not run the command: not a fault that the candidate can fix.
_NOT_RUN_EXIT_CODES = frozenset({125, 126, 127})


@dataclass
class CandidateCheckOutcome:
    results: list[dict[str, Any]] = field(default_factory=list)  # may be saved
    failures: list[dict[str, Any]] = field(default_factory=list)  # only for the worker
    stop_reason: str | None = None
    complete: bool = False  # every selected check ran
    unavailable: bool = False


def _excerpt(text: str, truncated: bool) -> str | None:
    """Return a bounded part of one stream, or None when it must not be sent."""
    cleaned = "".join(
        char for char in _ANSI_RE.sub("", text)
        if char in "\n\t" or not unicodedata.category(char).startswith("C")
    )
    # Screened whole and before cutting, also with color codes removed: a cut or a code can hide a match.
    for candidate in dict.fromkeys((text, cleaned)):
        escaped = json.dumps(candidate, ensure_ascii=False)
        if (
            sources._contains_obvious_secret(candidate)
            or sources._contains_obvious_secret(escaped)
            or _PRIVATE_KEY_RE.search(candidate)
            or _SECRET_ASSIGNMENT_RE.search(candidate)
            or _AUTH_CREDENTIAL_RE.search(candidate)
            or _URL_USERINFO_RE.search(candidate)
            or any(pattern.search(candidate) for pattern in _TOKEN_RES)
        ):
            return None
    raw = cleaned.encode("utf-8", "replace")
    if len(raw) <= MAX_CHECK_STREAM_BYTES:
        return cleaned
    if truncated:  # the end was not captured
        return raw[:MAX_CHECK_STREAM_BYTES].decode("utf-8", "ignore")
    head = MAX_CHECK_STREAM_BYTES // 4
    return (
        raw[:head].decode("utf-8", "ignore") + "\n[...]\n"
        + raw[-(MAX_CHECK_STREAM_BYTES - head):].decode("utf-8", "ignore")
    )


def _add_failure(outcome: CandidateCheckOutcome, check_id: str, result: dict[str, Any]) -> None:
    item: dict[str, Any] = {
        "check_id": check_id,
        "exit_code": result.get("returncode"),
        "timed_out": result.get("timed_out"),
    }
    for stream in ("stdout", "stderr"):
        truncated = bool(result.get(f"{stream}_truncated"))
        excerpt = _excerpt(result.get(stream) or "", truncated)
        if excerpt is None:
            item[f"{stream}_omitted"] = "credential_like_text"
            continue
        if not excerpt:
            continue
        candidate = {**item, stream: excerpt}
        size = len(json.dumps([*outcome.failures, candidate], ensure_ascii=False).encode("utf-8", "replace"))
        if size > MAX_CHECK_FEEDBACK_JSON_BYTES or sources._contains_obvious_secret(
            json.dumps(candidate, ensure_ascii=False)
        ):
            item[f"{stream}_omitted"] = "size_limit" if size > MAX_CHECK_FEEDBACK_JSON_BYTES else "credential_like_text"
            continue
        item[stream] = excerpt
        if truncated or len(excerpt) < len(result.get(stream) or ""):
            item[f"{stream}_truncated"] = True
    outcome.failures.append(item)


def run_candidate_checks(
    export: Callable[[Path], Path],
    recipe: dict[str, Any],
    checks: list[dict[str, Any]],
    *,
    run_id: str,
    seconds: float,
    ttl_seconds: int,
) -> CandidateCheckOutcome:
    """Run ``checks`` once on the snapshot that ``export`` writes, within ``seconds``.

    The checks run in the preview isolation around a container that only waits, so the
    application is never started. Their output goes to the implement worker in bounded,
    screened parts and nowhere else. Nothing here says that a candidate passed.

    Raises PreviewError only when the container may be left behind, or when the stage
    lost the run. Anything else that stops the checks is named in ``stop_reason``.
    """
    outcome = CandidateCheckOutcome()
    deadline = time.monotonic() + seconds
    try:
        temporary = tempfile.TemporaryDirectory(prefix="factory-candidate-")
    except OSError:
        outcome.stop_reason = "snapshot_unavailable"
        return outcome
    with temporary as directory:
        try:
            snapshot = export(Path(directory).resolve() / "snapshot")
        except (OSError, ValueError):
            outcome.stop_reason = "snapshot_unavailable"
            return outcome
        deployment = None
        try:
            deployment = CheckDeployment(
                snapshot, recipe, run_id=run_id, ttl_seconds=ttl_seconds
            )
            with deployment as container:
                _run_in(container, checks, deadline, outcome)
        except PreviewStoppedError:
            raise
        except PreviewError:
            if deployment is not None and deployment.cleanup_status.get("status") not in {
                "removed", "not_started"
            }:
                raise
            outcome.stop_reason = "container_unavailable"
            outcome.complete = False
            outcome.failures.clear()
    return outcome


def _run_in(
    container: CheckDeployment,
    checks: list[dict[str, Any]],
    deadline: float,
    outcome: CandidateCheckOutcome,
) -> None:
    for check in checks:
        remaining = deadline - time.monotonic()
        if remaining < 1:
            outcome.stop_reason = "time_limit"
            return
        timeout = min(check["timeout_seconds"], remaining)
        result = container.run_command(check["argv"], timeout=timeout, output_limit=MAX_CHECK_CAPTURE_BYTES)
        code, timed_out = result.get("returncode"), result.get("timed_out") is True
        outcome.results.append(
            {"id": check["id"], "exit_code": code if type(code) is int else None, "timed_out": timed_out}
        )
        if timed_out and timeout < check["timeout_seconds"]:
            outcome.stop_reason = "time_limit"
            return
        if timed_out or (type(code) is int and code > 0 and code not in _NOT_RUN_EXIT_CODES):
            _add_failure(outcome, check["id"], result)
        elif code != 0 or type(code) is not int:
            outcome.unavailable = True
    # A stopped container also makes "docker exec" exit nonzero, which is not a finding.
    if outcome.failures and not container.alive():
        outcome.stop_reason = "container_unavailable"
        outcome.failures.clear()
        return
    outcome.complete = not outcome.unavailable


def run_residue(run_id: str) -> dict[str, Any]:
    """Read-only count of containers explicitly labeled as owned by one run."""
    if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise PreviewError("preview owner run ID is invalid")
    environment = _docker_environment()
    _context, endpoint, environment = _check_local_docker(environment)
    result = _bounded_process(
        [
            "docker",
            "--host",
            endpoint,
            "ps",
            "--all",
            "--filter",
            f"label=dark-factory.run_id={run_id}",
            "--format",
            '{{.ID}} {{.Label "dark-factory.run_id"}} {{.Label "dark-factory.expires_at"}}',
        ],
        timeout=8.0,
        output_limit=8_192,
        environment=environment,
    )
    if result["timed_out"] or result["returncode"] != 0 or result["stdout_truncated"]:
        return {"status": "unavailable"}
    active = 0
    expired = 0
    for line in result["stdout"].splitlines():
        fields = line.split()
        if (
            len(fields) != 3
            or re.fullmatch(r"[0-9a-f]{12,64}", fields[0]) is None
        ):
            return {"status": "invalid"}
        if fields[1] != run_id:
            continue
        if fields[2] == "<no value>":
            active += 1
        elif re.fullmatch(r"[0-9]{1,12}", fields[2]) is not None:
            if int(fields[2], 10) <= int(time.time()):
                expired += 1
            else:
                active += 1
        else:
            return {"status": "invalid"}
    if active == 0 and expired == 0:
        return {"status": "absent", "active": 0, "expired": 0}
    return {"status": "present", "active": active, "expired": expired}


_REPOSITORY_TEST_LABEL = "dark-factory.kind=repository-test"


class RepositoryTestDeployment(PreviewDeployment):
    """Run only the designated repository test, without starting the application.

    Entering checks Docker and the image. The test runs as the container's only
    process, with the isolation and limits of a preview.
    """

    def _launch(self) -> None:
        return

    def _remove_expired_tests(self) -> None:
        """Remove test containers of this run that outlived their time limit.

        A force-killed Factory cannot remove its container, and a hanging test then
        keeps it running. Only expired containers that this run labeled as tests are
        touched. A failure here is left for the test command itself to report.
        """
        if self.run_id is None:
            return
        try:
            listed = self._docker(
                "ps", "--all", "--no-trunc",
                "--filter", f"label=dark-factory.run_id={self.run_id}",
                "--filter", f"label={_REPOSITORY_TEST_LABEL}",
                "--format", '{{.ID}} {{.Label "dark-factory.expires_at"}}',
                timeout=8.0,
            )
            if listed["returncode"] != 0:
                return
            for line in listed["stdout"].splitlines():
                match = re.fullmatch(r"([0-9a-f]{64}) ([0-9]{1,12})", line)
                if match is not None and int(match[2]) < time.time():
                    self._docker("rm", "--force", match[1], timeout=8.0)
        except PreviewStoppedError:
            raise
        except PreviewError:
            pass

    def run_test(self) -> dict[str, Any]:
        """Return the outcome. Raise PreviewError when Docker itself could not run it."""
        check_id = self.recipe["repository_test"]["check_id"]
        check = next(item for item in self.recipe["checks"] if item["id"] == check_id)
        exit_if_terminated()
        if "," in str(self.snapshot):
            raise PreviewError("snapshot path cannot be represented safely as a Docker mount")
        self._remove_expired_tests()
        command = [
            "run",
            *self._isolation_arguments(),
            # The test is the only process: a HEALTHCHECK of the image has nothing to check.
            "--no-healthcheck",
            "--workdir=/workspace",
            "--mount",
            f"type=bind,src={self.snapshot},dst=/workspace,readonly,bind-propagation=rprivate",
            "--env=HOME=/tmp",
            "--env=PYTHONDONTWRITEBYTECODE=1",
            f"--entrypoint={check['argv'][0]}",
        ]
        # The same owner labels as a preview, so that a container left by a killed process is found.
        if self.run_id is not None:
            self.expires_at = int(time.time()) + math.ceil(check["timeout_seconds"])
            command += [
                "--label", f"dark-factory.run_id={self.run_id}",
                "--label", f"dark-factory.expires_at={self.expires_at}",
                "--label", _REPOSITORY_TEST_LABEL,
            ]
        command += [
            self.image_id,
            *check["argv"][1:],
        ]
        # Until the command ends by itself, the container has to be looked for.
        self._start_attempted = self._start_unconfirmed = True
        with tempfile.TemporaryDirectory() as directory:
            # Docker writes the ID here once the container exists. A timed-out test whose
            # container has already removed itself is then known to leave nothing to create.
            cidfile = Path(directory) / "cid"
            command.insert(1, f"--cidfile={cidfile}")
            try:
                result = self._docker(
                    *command,
                    timeout=check["timeout_seconds"],
                    output_limit=MAX_REPOSITORY_TEST_OUTPUT_BYTES,
                    keep_tail=True,
                )
            except PreviewError as exc:
                # As for a preview: only a command that had started may still create the container.
                self._start_unconfirmed = isinstance(exc, PreviewStoppedError) and exc.started
                raise
            finally:
                try:
                    created = cidfile.read_text(encoding="ascii").strip()
                except (OSError, UnicodeError):
                    created = ""
                if re.fullmatch(r"[0-9a-f]{64}", created):
                    self.container_id = created
                    self._start_unconfirmed = False
        code = result["returncode"]
        if not result["timed_out"]:
            # 125 to 127 with a daemon message: the Engine could not start the command.
            if (
                code is None or code < 0
                or code in {125, 126, 127}
                and any(text in result["stderr"] for text in ("Error response from daemon", "docker: "))
            ):
                raise PreviewError("Docker could not run the repository test")
            self._start_unconfirmed = False
        counts = [
            int(count) for stream in ("stdout", "stderr")
            # Colored output puts escape sequences around the summary.
            for count in _TEST_COUNT_RE.findall(_ANSI_RE.sub("", result.get(stream) or ""))
        ]
        output = safe_output_tail(result)
        no_tests = 0 in counts  # also when another suite of the same run reported some
        if no_tests:
            output += "\nFactory: the test command reported 0 tests, which is not a pass."
        return {
            "check_id": check_id,
            "passed": code == 0 and not result["timed_out"] and not no_tests,
            "exit_code": code,
            "timed_out": result["timed_out"],
            "reported_tests": max(counts) if counts else None,
            "output": output,
        }


def serve(snapshot: Path | str, recipe: dict[str, Any], *, port: int = 0) -> str:
    """Start a health-checked preview and serve it at a loopback URL."""
    with deployment(snapshot, recipe) as environment:
        return environment.serve(port=port)
