"""Bounded runtime evidence for model adapter calls.

Requested settings, applied local limits, and independently observed values are
kept in separate fields. This module accepts only fixed, JSON-safe metadata and
is shared by persistence and status projections.
"""

from __future__ import annotations

import re
from typing import Any, Callable, NamedTuple


_STAGES = frozenset(
    {"analyze", "graph", "requirements", "spec", "implement", "preview", "verify", "report"}
)
# Issue triage and CodeKB drafts are adapter calls recorded in the same bounded
# runtime profile, but they are not workflow stages. Issue triage cannot receive
# a timeout override.
_TIMEOUT_STAGES = _STAGES | {"codekb"}
_CALL_RECORD_STAGES = _TIMEOUT_STAGES | {"issue_triage"}
_ROLES = frozenset({"worker", "reviewer"})
_MODEL = "codex-default"
# Requested by earlier releases, so that their saved runs stay readable.
_EARLIER_MODELS = ("gpt-6-luna",)
# The default effort of every Codex call; FACTORY_CODEX_EFFORT overrides it.
_EFFORT = "high"
CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORT_VARIABLE = "FACTORY_CODEX_EFFORT"
_CODEX_VERSION = "0.162.1"
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
DEFAULT_TIMEOUT_SECONDS = 1_800
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 7_200
_MAX_ELAPSED_MS = 86_400_000
_OUTCOMES = frozenset({"completed", "timed_out", "failed", "preflight_failed"})
_OBSERVATION_STATUSES = frozenset({"observed", "unobserved"})
CLAUDE_MODEL = "claude-opus-5-5"
# The default effort of every Claude Code call; FACTORY_CLAUDE_EFFORT overrides it.
CLAUDE_EFFORT = "high"
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_EFFORT_VARIABLE = "FACTORY_CLAUDE_EFFORT"
_CLAUDE_MIN_VERSION = (2, 1, 351)


def claude_version_supported(value: Any) -> bool:
    """Accept the verified Claude Code release and later ones in the same major."""

    if not isinstance(value, str) or len(value) > 32 or _VERSION_RE.fullmatch(value) is None:
        return False
    parts = tuple(int(part) for part in value.split("."))
    return parts[0] == _CLAUDE_MIN_VERSION[0] and parts >= _CLAUDE_MIN_VERSION


def is_claude_model(value: Any) -> bool:
    """Accept the requested model or a dated release of that same model."""

    return isinstance(value, str) and (
        re.fullmatch(re.escape(CLAUDE_MODEL) + r"(?:-[0-9]{8})?", value) is not None
    )


class _Executor(NamedTuple):
    model: str
    effort: str
    version_supported: Callable[[Any], bool]
    version_source: str
    provider_source: str
    provider_model_supported: Callable[[Any], bool]
    earlier_models: tuple[str, ...] = ()
    # Other effort levels a record may have requested; ``effort`` is the default.
    other_efforts: tuple[str, ...] = ()


# Each executor has one fixed set of values, so a record cannot mix two of them.
_EXECUTORS = {
    "codex-cli": _Executor(
        _MODEL, _EFFORT, lambda value: value == _CODEX_VERSION,
        "codex --version", "codex JSONL events", lambda value: True, _EARLIER_MODELS,
        other_efforts=CODEX_EFFORTS,
    ),
    "claude-code": _Executor(
        CLAUDE_MODEL, CLAUDE_EFFORT, claude_version_supported,
        "claude --version", "claude stream-json events", is_claude_model,
        other_efforts=CLAUDE_EFFORTS,
    ),
}


class RuntimeProfileError(ValueError):
    """Raised when runtime evidence is outside the fixed safe schema."""


def make_call_record(
    *,
    stage: str,
    role: str,
    executor_kind: str = "codex-cli",
    requested_model: str | None = None,
    requested_effort: str | None = None,
    requested_timeout_seconds: int,
    effective_timeout_seconds: int,
    elapsed_ms: int | None,
    outcome: str,
    executor_version: str | None = None,
    executor_version_source: str | None = None,
    provider_model_status: str = "unobserved",
    provider_model: str | None = None,
    provider_model_source: str | None = None,
    provider_effort_status: str = "unobserved",
    provider_effort: str | None = None,
    provider_effort_source: str | None = None,
) -> dict[str, Any]:
    """Build and validate one adapter-call record without filling observations."""

    profile = _EXECUTORS.get(executor_kind) if isinstance(executor_kind, str) else None
    if profile is None:
        raise RuntimeProfileError("Runtime executor observation is invalid")
    return validate_call_record(
        {
            "stage": stage,
            "role": role,
            "requested": {
                "model": profile.model if requested_model is None else requested_model,
                "effort": profile.effort if requested_effort is None else requested_effort,
                "timeout_seconds": requested_timeout_seconds,
            },
            "effective": {"timeout_seconds": effective_timeout_seconds},
            "observed": {
                "elapsed_ms": elapsed_ms,
                "outcome": outcome,
                "executor": {
                    "kind": executor_kind,
                    "version": executor_version,
                    "status": "observed" if executor_version is not None else "unobserved",
                    "source": executor_version_source,
                },
                "provider_model": {
                    "status": provider_model_status,
                    "value": provider_model,
                    "source": provider_model_source,
                },
                "provider_effort": {
                    "status": provider_effort_status,
                    "value": provider_effort,
                    "source": provider_effort_source,
                },
            },
        }
    )


def validate_call_record(value: Any, *, stage: str | None = None) -> dict[str, Any]:
    """Return a fresh bounded record or reject malformed/untrusted metadata."""

    if not isinstance(value, dict) or set(value) != {"stage", "role", "requested", "effective", "observed"}:
        raise RuntimeProfileError("Runtime call record schema is invalid")
    stage_value = value.get("stage")
    role = value.get("role")
    if (
        not isinstance(stage_value, str)
        or stage_value not in _CALL_RECORD_STAGES
        or (stage is not None and stage_value != stage)
    ):
        raise RuntimeProfileError("Runtime call record stage is invalid")
    if not isinstance(role, str) or role not in _ROLES:
        raise RuntimeProfileError("Runtime call record role is invalid")

    requested = value.get("requested")
    effective = value.get("effective")
    observed = value.get("observed")
    executor = observed.get("executor") if isinstance(observed, dict) else None
    kind = executor.get("kind") if isinstance(executor, dict) else None
    profile = _EXECUTORS.get(kind) if isinstance(kind, str) else None
    if profile is None:
        raise RuntimeProfileError("Runtime executor observation is invalid")
    if (
        not isinstance(requested, dict)
        or set(requested) != {"model", "effort", "timeout_seconds"}
        or not isinstance(requested.get("model"), str)
        or requested.get("model") not in (profile.model, *profile.earlier_models)
        or not isinstance(requested.get("effort"), str)
        or requested.get("effort") not in (profile.effort, *profile.other_efforts)
        or type(requested.get("timeout_seconds")) is not int
        or not 1 <= requested["timeout_seconds"] <= MAX_TIMEOUT_SECONDS
    ):
        raise RuntimeProfileError("Runtime requested settings are invalid")
    if (
        not isinstance(effective, dict)
        or set(effective) != {"timeout_seconds"}
        or type(effective.get("timeout_seconds")) is not int
        or not 1 <= effective["timeout_seconds"] <= MAX_TIMEOUT_SECONDS
    ):
        raise RuntimeProfileError("Runtime effective settings are invalid")
    if not isinstance(observed, dict) or set(observed) != {
        "elapsed_ms",
        "outcome",
        "executor",
        "provider_model",
        "provider_effort",
    }:
        raise RuntimeProfileError("Runtime observations are invalid")
    elapsed = observed.get("elapsed_ms")
    if elapsed is not None and (type(elapsed) is not int or not 0 <= elapsed <= _MAX_ELAPSED_MS):
        raise RuntimeProfileError("Runtime elapsed time is invalid")
    outcome = observed.get("outcome")
    if not isinstance(outcome, str) or outcome not in _OUTCOMES:
        raise RuntimeProfileError("Runtime outcome is invalid")

    if set(executor) != {"kind", "version", "status", "source"}:
        raise RuntimeProfileError("Runtime executor observation is invalid")
    if (
        not isinstance(executor.get("status"), str)
        or executor.get("status") not in _OBSERVATION_STATUSES
    ):
        raise RuntimeProfileError("Runtime executor observation is invalid")
    version = executor.get("version")
    version_status = executor.get("status")
    version_source = executor.get("source")
    if version_status == "observed":
        if not profile.version_supported(version) or version_source != profile.version_source:
            raise RuntimeProfileError("Runtime executor observation is unsupported")
    elif version is not None or version_source is not None:
        raise RuntimeProfileError("Unobserved runtime executor values must remain empty")

    for key in ("provider_model", "provider_effort"):
        item = observed.get(key)
        if not isinstance(item, dict) or set(item) != {"status", "value", "source"}:
            raise RuntimeProfileError("Runtime provider observation is invalid")
        status = item.get("status")
        reported = item.get("value")
        source = item.get("source")
        if not isinstance(status, str) or status not in _OBSERVATION_STATUSES:
            raise RuntimeProfileError("Runtime provider observation status is invalid")
        if status == "unobserved":
            if reported is not None or source is not None:
                raise RuntimeProfileError("Unobserved provider values must remain empty")
        elif reported is None or source != profile.provider_source:
            raise RuntimeProfileError("Observed provider values require an approved source")
        elif key == "provider_model" and (
            not isinstance(reported, str)
            or len(reported) > 128
            or not profile.provider_model_supported(reported)
        ):
            raise RuntimeProfileError("Observed provider model is invalid")
        elif key == "provider_effort" and (
            not isinstance(reported, str)
            or reported not in {"minimal", "low", "medium", "high", "xhigh", "max"}
        ):
            raise RuntimeProfileError("Observed provider effort is invalid")

    if outcome == "timed_out" and elapsed is None:
        raise RuntimeProfileError("Timeout evidence requires an observed duration")

    # Build an exact fresh JSON-safe projection: callers cannot mutate stored input.
    result = {
        "stage": stage_value,
        "role": role,
        "requested": {
            "model": requested["model"],
            "effort": requested["effort"],
            "timeout_seconds": requested["timeout_seconds"],
        },
        "effective": {"timeout_seconds": effective["timeout_seconds"]},
        "observed": {
            "elapsed_ms": elapsed,
            "outcome": outcome,
            "executor": {
                "kind": kind,
                "version": version,
                "status": version_status,
                "source": version_source,
            },
            "provider_model": {"status": observed["provider_model"]["status"], "value": observed["provider_model"]["value"], "source": observed["provider_model"]["source"]},
            "provider_effort": {"status": observed["provider_effort"]["status"], "value": observed["provider_effort"]["value"], "source": observed["provider_effort"]["source"]},
        },
    }
    return result


def project_call_records(value: Any, *, stage: str | None = None) -> list[dict[str, Any]]:
    """Project a bounded list of records, dropping invalid legacy/foreign data."""

    if not isinstance(value, list) or len(value) > 16:
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        try:
            result.append(validate_call_record(item, stage=stage))
        except RuntimeProfileError:
            continue
    return result


def validate_timeout_overrides(value: Any) -> dict[tuple[str, str], int]:
    """Validate operator overrides keyed by ``(stage, role)``; unknown keys fail closed."""

    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > len(_TIMEOUT_STAGES) * len(_ROLES):
        raise RuntimeProfileError("Runtime timeout overrides are invalid")
    result: dict[tuple[str, str], int] = {}
    for key, seconds in value.items():
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or key[0] not in _TIMEOUT_STAGES
            or key[1] not in _ROLES
            or type(seconds) is not int
            or not MIN_TIMEOUT_SECONDS <= seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise RuntimeProfileError("Runtime timeout override is outside the allowed range")
        result[key] = seconds
    return result
