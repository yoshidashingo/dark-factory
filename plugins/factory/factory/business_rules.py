"""Operator-approved machine rules tied to reviewed, pinned knowledge.

Machine rules are stored separately from the knowledge text that motivated
them. This module never derives a predicate from prose and never sends
candidate observations or expected results to a model.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from . import knowledge, preview, sources
from .sources import Repository, SourceError


MAX_MINOR_UNITS = 2_147_483_647
MAX_DEPENDENCY_PATHS = 32
MAX_RULES_PER_TICKET = 10
MAX_OBSERVER_CASES = 8
MAX_OBSERVER_OUTPUT_BYTES = 16 * 1024
MAX_INITIAL_LEDGER_ENTRIES = 1
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_RULE_ID_RE = re.compile(r"rule:[0-9a-f]{64}\Z")
_FACT_ID_RE = re.compile(r"fact:[0-9a-f]{64}\Z")
_CURRENCY_RE = re.compile(r"[A-Z]{3}\Z")


class BusinessRuleError(ValueError):
    """Raised when an approved machine rule is malformed, stale, or unsafe."""


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        raise BusinessRuleError("machine rule data is not valid bounded JSON") from exc


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _full_revision(repo: Repository, revision: Any) -> str:
    if not isinstance(repo, Repository):
        raise BusinessRuleError("repo must be a pinned Repository")
    if not isinstance(revision, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise BusinessRuleError("revision must be a full lowercase Git object ID")
    try:
        result = sources.git_run(
            repo.root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
        ).stdout.decode("ascii", "strict").strip()
    except (SourceError, UnicodeError) as exc:
        raise BusinessRuleError("pinned revision is unavailable") from exc
    if result != revision:
        raise BusinessRuleError("revision does not identify the exact pinned commit")
    return result


def _issue_scope(issue: Any) -> dict[str, Any]:
    from . import issue_intake

    try:
        owner, name, number, _canonical_url = issue_intake._issue_identity(issue)
    except (issue_intake.IssueIntakeError, TypeError, KeyError) as exc:
        raise BusinessRuleError("issue identity must be an exact canonical GitHub issue") from exc
    return {
        "repository": f"{owner}/{name}",
        "issue_number": number,
        "canonical_url": f"https://github.com/{owner}/{name}/issues/{number}",
    }


def _assert_repository(repo: Repository, scope: dict[str, Any]) -> None:
    origin = sources._github_origin(repo)
    owner, name = scope["repository"].split("/", 1)
    if origin is None or (owner.casefold(), name.casefold()) != origin:
        raise BusinessRuleError("issue repository does not match the pinned GitHub origin")


def _path(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not sources._safe_relative_path(value)
        or len(value.encode("utf-8", "strict")) > 1_024
        or any(sources._windows_component_violations(part) for part in value.split("/"))
        or sources._is_sensitive_path(value)
    ):
        raise BusinessRuleError(f"{label} must be a Windows-safe repository-relative path")
    return value


def _paths(values: Any, label: str) -> list[str]:
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_DEPENDENCY_PATHS:
        raise BusinessRuleError(f"{label} must contain 1 to {MAX_DEPENDENCY_PATHS} paths")
    result = [_path(value, label) for value in values]
    keys = [unicodedata.normalize("NFC", value).casefold() for value in result]
    if len(set(keys)) != len(keys):
        raise BusinessRuleError(f"{label} contains duplicate or normalized-colliding paths")
    return sorted(result)


def _grant_paths(values: Any) -> set[str]:
    if not isinstance(values, (list, tuple)) or len(values) > sources.MAX_SOURCE_FILES:
        raise BusinessRuleError("allowed_paths must be a bounded list")
    result = [_path(value, "allowed_paths") for value in values]
    keys = [unicodedata.normalize("NFC", value).casefold() for value in result]
    if len(set(keys)) != len(keys):
        raise BusinessRuleError("allowed_paths contains duplicate or normalized-colliding paths")
    return set(result)


def _validate_paths_in_tree(repo: Repository, revision: str, paths: set[str]) -> None:
    try:
        tree = sources.validate_committed_paths(repo, revision)
        for path in paths:
            sources.read_pinned_blob(repo, revision, path, max_bytes=sources.MAX_BLOB_BYTES)
    except SourceError as exc:
        raise BusinessRuleError("machine rule origin or dependency is not a safe pinned text file") from exc
    for item in tree["violations"]:
        if item.get("path") in paths:
            raise BusinessRuleError("machine rule origin or dependency has a Windows-incompatible path")
    for item in tree["collisions"]:
        if paths.intersection(item["paths"]):
            raise BusinessRuleError("machine rule origin or dependency has a Windows-normalized path collision")


def _integer(value: Any, label: str, *, minimum: int = 0, maximum: int = MAX_MINOR_UNITS) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise BusinessRuleError(f"{label} must be an integer from {minimum} through {maximum}")
    return value


def _predicate(value: Any) -> dict[str, Any]:
    expected = {"op", "metric", "event_model", "limit_minor", "min_minor", "max_minor", "currency"}
    if not isinstance(value, dict) or set(value) != expected:
        raise BusinessRuleError("machine predicate has an invalid schema")
    maximum = _integer(value.get("max_minor"), "max_minor", maximum=MAX_MINOR_UNITS)
    minimum = _integer(value.get("min_minor"), "min_minor", maximum=maximum)
    limit = _integer(value.get("limit_minor"), "limit_minor", maximum=maximum)
    currency = value.get("currency")
    if (
        value.get("op") != "le"
        or value.get("metric") != "amount_minor"
        or value.get("event_model") != "single_refund"
        or minimum != 0
        or not isinstance(currency, str)
        or not _CURRENCY_RE.fullmatch(currency)
    ):
        raise BusinessRuleError("machine predicate must be a single-refund nonnegative minor-unit limit")
    return {
        "op": "le", "metric": "amount_minor", "event_model": "single_refund",
        "limit_minor": limit, "min_minor": minimum, "max_minor": maximum,
        "currency": currency,
    }


def _recipe(recipe: Any, check_id: Any) -> tuple[dict[str, Any], str]:
    normalized = preview.normalize_recipe(recipe)
    if not isinstance(check_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", check_id):
        raise BusinessRuleError("operator acceptance check ID is invalid")
    checks = [item for item in normalized["checks"] if item["id"] == check_id]
    if len(checks) != 1 or checks[0]["category"] != "acceptance":
        raise BusinessRuleError("operator acceptance check ID must select exactly one acceptance check")
    argv = checks[0]["argv"]
    if (
        len(argv) != 4 or argv[:3] != ["python3", "-I", "-c"]
        or not argv[3]
    ):
        raise BusinessRuleError(
            "operator acceptance adapter must be a frozen recipe-pinned python3 -I -c command"
        )
    return normalized, hashlib.sha256(_canonical(normalized)).hexdigest()


def _knowledge_chain(
    repo: Repository, *, system: str, rule_id: str, revision: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    result = knowledge.list_knowledge(repo, system=system, revision=revision)
    rules = {item["id"]: item for item in result["rules"]}
    facts = {item["id"]: item for item in result["facts"]}
    rule = rules.get(rule_id)
    if rule is None or rule.get("freshness") != "current" or rule.get("invalidated_at") is not None:
        raise BusinessRuleError("machine rule must reference a current reviewed rule in its system")
    fact = facts.get(rule.get("fact_id"))
    if fact is None or fact.get("freshness") != "current" or fact.get("invalidated_at") is not None:
        raise BusinessRuleError("machine rule must reference the current reviewed backing fact")
    if (
        rule.get("system") != system
        or fact.get("system") != system
        or rule.get("origin_revision") != fact.get("revision")
        or rule.get("validated_revision") != fact.get("validated_revision")
    ):
        raise BusinessRuleError("reviewed rule and backing fact do not form a same-system current chain")
    return rule, fact


def _origin(repo: Repository, revision: str, fact: dict[str, Any]) -> dict[str, Any]:
    try:
        evidence = knowledge.source_range(
            repo, revision, fact["path"], fact["start_line"], fact["end_line"],
            expected_blob=fact["blob"],
        )
    except (knowledge.KnowledgeError, SourceError, KeyError) as exc:
        raise BusinessRuleError("backing fact origin is unavailable at the pinned revision") from exc
    if (
        evidence.get("omission_reason") is not None
        or evidence.get("blob") != fact["blob"]
        or evidence.get("sha256") != fact["evidence_sha256"]
    ):
        raise BusinessRuleError("backing fact origin blob, range, or hash is stale")
    return {
        "blob": fact["blob"], "path": fact["path"],
        "start_line": fact["start_line"], "end_line": fact["end_line"],
        "sha256": fact["evidence_sha256"],
    }


def _binding_record_valid(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    required = {
        "id", "scope", "system", "knowledge_id", "rule_id", "fact_id", "reviewers",
        "origin", "dependency_paths", "predicate", "acceptance", "revision",
        "expectation_sha256", "approved", "generation", "invalidated_at", "invalidation_reason",
    }
    if frozenset(item) not in {
        frozenset(required), frozenset(required | {"invalidated_by"}),
        frozenset(required | {"legacy_text"}),
        frozenset(required | {"invalidated_by", "legacy_text"}),
    }:
        return False
    try:
        if (
            not isinstance(item["system"], str) or not knowledge._SYSTEM_RE.fullmatch(item["system"])
            or not isinstance(item["scope"], dict)
            or set(item["scope"]) != {"repository", "issue_number", "canonical_url"}
            or not isinstance(item["scope"]["repository"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", item["scope"]["repository"]) is None
            or type(item["scope"]["issue_number"]) is not int
            or not 1 <= item["scope"]["issue_number"] <= 2_147_483_647
            or item["scope"]["canonical_url"] != (
                f"https://github.com/{item['scope']['repository']}/issues/{item['scope']['issue_number']}"
            )
            or item["knowledge_id"] != item["rule_id"]
            or not isinstance(item["rule_id"], str) or not _RULE_ID_RE.fullmatch(item["rule_id"])
            or not isinstance(item["fact_id"], str) or not _FACT_ID_RE.fullmatch(item["fact_id"])
            or not isinstance(item["reviewers"], dict)
            or set(item["reviewers"]) != {"operator", "rule", "fact"}
            or any(not isinstance(value, str) or not knowledge._REVIEWER_RE.fullmatch(value)
                   for value in item["reviewers"].values())
            or not isinstance(item["origin"], dict)
            or set(item["origin"]) != {"blob", "path", "start_line", "end_line", "sha256"}
            or not isinstance(item["origin"]["blob"], str) or not knowledge._OID_RE.fullmatch(item["origin"]["blob"])
            or _path(item["origin"]["path"], "origin.path") != item["origin"]["path"]
            or type(item["origin"]["start_line"]) is not int
            or type(item["origin"]["end_line"]) is not int
            or not 1 <= item["origin"]["start_line"] <= item["origin"]["end_line"] <= 4_001
            or not isinstance(item["origin"]["sha256"], str) or not _SHA256_RE.fullmatch(item["origin"]["sha256"])
            or _paths(item["dependency_paths"], "dependency_paths") != item["dependency_paths"]
            or _predicate(item["predicate"]) != item["predicate"]
            or not isinstance(item["acceptance"], dict)
            or set(item["acceptance"]) != {"check_id", "recipe_sha256"}
            or not isinstance(item["acceptance"]["check_id"], str)
            or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", item["acceptance"]["check_id"]) is None
            or not isinstance(item["acceptance"]["recipe_sha256"], str)
            or not _SHA256_RE.fullmatch(item["acceptance"]["recipe_sha256"])
            or not isinstance(item["expectation_sha256"], str)
            or not _SHA256_RE.fullmatch(item["expectation_sha256"])
            or item["expectation_sha256"] != _expectation_sha256(item["predicate"])
            or not isinstance(item["revision"], str) or not knowledge._OID_RE.fullmatch(item["revision"])
            or item["approved"] is not True
            or type(item["generation"]) is not int or item["generation"] < 1
        ):
            return False
        payload = {key: value for key, value in item.items() if key not in {
            "id", "invalidated_at", "invalidation_reason", "invalidated_by", "legacy_text",
        }}
        if item["id"] != "machine-rule:" + _sha256(payload):
            return False
        if "legacy_text" in item and not knowledge._record_text_valid(item["legacy_text"], allow_empty=True):
            return False
        invalidated_at = item["invalidated_at"]
        reason = item["invalidation_reason"]
        if invalidated_at is None:
            return reason is None and "invalidated_by" not in item
        return (
            isinstance(invalidated_at, str) and knowledge._OID_RE.fullmatch(invalidated_at) is not None
            and knowledge._record_text_valid(reason)
            and isinstance(item.get("invalidated_by"), str)
            and knowledge._REVIEWER_RE.fullmatch(item["invalidated_by"]) is not None
        )
    except (BusinessRuleError, KeyError, TypeError, UnicodeError, ValueError):
        return False


def _read_bindings(repo: Repository) -> list[dict[str, Any]]:
    path = knowledge._private_knowledge_dir(repo) / "machine_rules.json"
    try:
        records = knowledge._read_records(path, "machine_rules")
    except knowledge.KnowledgeError as exc:
        raise BusinessRuleError("private machine rule store is invalid") from exc
    if any(not _binding_record_valid(item) for item in records):
        raise BusinessRuleError("private machine rule store is malformed")
    return records


def add(
    repo: Repository,
    *,
    issue: dict[str, Any],
    system: str,
    revision: str,
    rule_id: str,
    dependency_paths: list[str],
    predicate: dict[str, Any],
    recipe: dict[str, Any],
    check_id: str,
    reviewer: str,
    approved: bool,
    legacy_text: str | None = None,
    reapprove: bool = False,
) -> dict[str, Any]:
    """Store one explicitly approved, typed ticket binding in private state."""
    pinned = _full_revision(repo, revision)
    scope = _issue_scope(issue)
    _assert_repository(repo, scope)
    if not isinstance(system, str) or not knowledge._SYSTEM_RE.fullmatch(system):
        raise BusinessRuleError("machine rule system is invalid")
    if not isinstance(reviewer, str) or not knowledge._REVIEWER_RE.fullmatch(reviewer) or approved is not True:
        raise BusinessRuleError("machine rule requires an explicit named operator approval")
    if legacy_text is not None and not knowledge._record_text_valid(legacy_text, allow_empty=True):
        raise BusinessRuleError("optional legacy text is invalid")
    dependency_paths = _paths(dependency_paths, "dependency_paths")
    predicate = _predicate(predicate)
    try:
        normalized_recipe, recipe_sha256 = _recipe(recipe, check_id)
    except preview.PreviewError as exc:
        raise BusinessRuleError("operator acceptance recipe is invalid") from exc
    rule, fact = _knowledge_chain(repo, system=system, rule_id=rule_id, revision=pinned)
    origin = _origin(repo, pinned, fact)
    _validate_paths_in_tree(repo, pinned, set(dependency_paths) | {origin["path"]})
    acceptance = {"check_id": check_id, "recipe_sha256": recipe_sha256}
    expectation_sha256 = _expectation_sha256(predicate)
    _ = normalized_recipe

    records = _read_bindings(repo)
    matching = [item for item in records if item["scope"] == scope]
    matching_systems = {item["system"] for item in matching}
    if matching_systems and matching_systems != {system}:
        raise BusinessRuleError("exact ticket already has machine bindings in a different system")
    active_scope = [item for item in matching if item["invalidated_at"] is None]
    if active_scope:
        current = knowledge.list_knowledge(repo, system=system, revision=pinned)
        current_rules = {item["id"]: item for item in current["rules"]}
        current_facts = {item["id"]: item for item in current["facts"]}
        for prior in active_scope:
            prior_rule = current_rules.get(prior["rule_id"])
            prior_fact = current_facts.get(prior["fact_id"])
            if (
                prior["revision"] != pinned or prior_rule is None or prior_fact is None
                or prior_rule.get("freshness") != "current"
                or prior_fact.get("freshness") != "current"
            ):
                raise BusinessRuleError(
                    "stale ticket binding must be explicitly invalidated before a new approval"
                )
    matching_rule = [item for item in matching if item["system"] == system and item["rule_id"] == rule_id]
    active = [item for item in matching_rule if item["invalidated_at"] is None]
    reviewers = {"operator": reviewer, "rule": rule["reviewer"], "fact": fact["reviewer"]}
    payload = {
        "scope": scope, "system": system, "knowledge_id": rule_id,
        "rule_id": rule_id, "fact_id": fact["id"], "reviewers": reviewers,
        "origin": origin, "dependency_paths": dependency_paths,
        "predicate": predicate, "acceptance": acceptance,
        "expectation_sha256": expectation_sha256, "revision": pinned,
        "approved": True,
        "generation": max((item["generation"] for item in matching_rule), default=0) + 1,
    }
    candidate_id = "machine-rule:" + _sha256(payload)
    if active:
        immutable = dict(payload)
        immutable.pop("generation")
        same = []
        for prior in active:
            prior_payload = {key: value for key, value in prior.items() if key not in {
                "id", "invalidated_at", "invalidation_reason", "invalidated_by", "legacy_text", "generation",
            }}
            if prior_payload == immutable:
                same.append(prior)
        if len(active) == 1 and len(same) == 1:
            knowledge.materialize_knowledge(repo, system=system)
            return {"id": same[0]["id"], "status": "already_approved", "scope": scope,
                    "system": system, "rule_id": rule_id, "revision": pinned}
        raise BusinessRuleError("an active machine rule already exists for this ticket and knowledge ID")
    if matching_rule and not reapprove:
        raise BusinessRuleError("prior approval exists; explicit --reapprove is required")
    if reapprove and not matching_rule:
        raise BusinessRuleError("--reapprove requires a prior invalidated approval")
    if len(active_scope) >= MAX_RULES_PER_TICKET:
        raise BusinessRuleError("exact ticket already has the maximum number of active machine rules")
    record = dict(payload, id=candidate_id, invalidated_at=None, invalidation_reason=None)
    if legacy_text is not None:
        record["legacy_text"] = legacy_text
    if not _binding_record_valid(record):
        raise BusinessRuleError("approved machine rule failed private store validation")
    records.append(record)
    try:
        knowledge._write_records(knowledge._private_knowledge_dir(repo) / "machine_rules.json", "machine_rules", records)
    except knowledge.KnowledgeError as exc:
        raise BusinessRuleError("private machine rule store could not be saved") from exc
    knowledge.materialize_knowledge(repo, system=system)
    return {"id": candidate_id, "status": "approved", "scope": scope, "system": system,
            "rule_id": rule_id, "revision": pinned}


def invalidate(
    repo: Repository, *, binding_id: str, revision: str, reviewer: str, reason: str,
) -> dict[str, Any]:
    pinned = _full_revision(repo, revision)
    if (
        not isinstance(binding_id, str) or not re.fullmatch(r"machine-rule:[0-9a-f]{64}", binding_id)
        or not isinstance(reviewer, str) or not knowledge._REVIEWER_RE.fullmatch(reviewer)
        or not knowledge._record_text_valid(reason)
    ):
        raise BusinessRuleError("machine rule invalidation requires an ID, reviewer, and reason")
    records = _read_bindings(repo)
    for item in records:
        if item["id"] == binding_id:
            if item["invalidated_at"] is not None:
                # Publish again: an earlier attempt may have saved the
                # invalidation and then failed to update the catalog.
                knowledge.materialize_knowledge(repo, system=item["system"])
                return {"id": binding_id, "status": "invalidated", "revision": item["invalidated_at"]}
            item["invalidated_at"] = pinned
            item["invalidation_reason"] = reason.strip()
            item["invalidated_by"] = reviewer
            knowledge._write_records(knowledge._private_knowledge_dir(repo) / "machine_rules.json", "machine_rules", records)
            knowledge.materialize_knowledge(repo, system=item["system"])
            return {"id": binding_id, "status": "invalidated", "revision": pinned}
    raise BusinessRuleError("machine rule binding was not found")


def _changed_paths(repo: Repository, before: str, after: str) -> set[str]:
    try:
        ancestor = sources.git_run(repo.root, "merge-base", "--is-ancestor", before, after, check=False)
        if ancestor.returncode != 0:
            raise BusinessRuleError("machine rule approval revision is not an ancestor of the pinned revision")
        result = sources.git_run(repo.root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", before, after)
    except SourceError as exc:
        raise BusinessRuleError("pinned Git diff for machine rule scope failed") from exc
    paths: set[str] = set()
    for raw in result.stdout.split(b"\0"):
        if raw:
            try:
                value = raw.decode("utf-8", "strict")
            except UnicodeDecodeError as exc:
                raise BusinessRuleError("pinned diff contains an invalid path") from exc
            paths.add(_path(value, "diff path"))
    return paths


def _make_cases(predicate: dict[str, Any]) -> list[dict[str, Any]]:
    limit = predicate["limit_minor"]
    maximum = predicate["max_minor"]
    amounts: list[tuple[str, int]] = [("zero", 0)]
    if limit > 0:
        amounts.append(("limit_minus_one", limit - 1))
    amounts.append(("at_limit", limit))
    if limit < maximum:
        amounts.append(("limit_plus_one", limit + 1))
    amounts.extend([("upper_bound", maximum), ("negative_one", -1), ("upper_bound_plus_one", maximum + 1)])
    if limit < maximum:
        amounts.append(("limit_plus_one_seeded", limit + 1))
    else:
        amounts.append(("negative_one_seeded", -1))
    if len(amounts) > MAX_OBSERVER_CASES:
        raise BusinessRuleError("deterministic business rule cases exceed the observer bound")
    return [{"case_id": case_id, "amount_minor": amount} for case_id, amount in amounts]


def _observer_cases(predicate: dict[str, Any]) -> list[dict[str, Any]]:
    """Add the private seed for one rejection without exposing it in public plans."""
    seeded_id = "limit_plus_one_seeded" if predicate["limit_minor"] < predicate["max_minor"] else "negative_one_seeded"
    return [
        {
            **case,
            "initial_ledger": [1] if case["case_id"] == seeded_id else [],
        }
        for case in _make_cases(predicate)
    ]


def _expectation_vectors(predicate: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            **case,
            "expected": _expected_state(
                case["amount_minor"], predicate, case["initial_ledger"],
            ),
        }
        for case in _observer_cases(predicate)
    ]


def _expectation_sha256(predicate: dict[str, Any]) -> str:
    """Bind approved cases, their private ledger seeds, and host oracle states."""
    return _sha256({
        "schema_version": 1,
        "predicate": predicate,
        "cases": _expectation_vectors(predicate),
    })


def _public_plan(record: dict[str, Any], revision: str, changed: set[str]) -> dict[str, Any]:
    binding = {
        "knowledge_id": record["knowledge_id"], "rule_id": record["rule_id"],
        "fact_id": record["fact_id"], "reviewers": dict(record["reviewers"]),
        "origin": dict(record["origin"]),
        "dependency_paths": list(record["dependency_paths"]),
    }
    return {
        "schema_version": 1,
        "binding_id": record["id"],
        "approval_generation": record["generation"],
        "scope": {**record["scope"], "system": record["system"], "revision": revision},
        "binding": binding,
        "predicate": dict(record["predicate"]),
        "acceptance": dict(record["acceptance"]),
        "expectation_sha256": record["expectation_sha256"],
        "cases": _make_cases(record["predicate"]),
        "affected_paths": sorted(changed.intersection(set(record["dependency_paths"]) | {record["origin"]["path"]})),
    }


def resolve(
    repo: Repository,
    issue: dict[str, Any],
    revision: str,
    allowed_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve only exact ticket bindings, rechecking their pinned provenance."""
    pinned = _full_revision(repo, revision)
    scope = _issue_scope(issue)
    records = [item for item in _read_bindings(repo) if item["scope"] == scope]
    if not records:
        return []
    _assert_repository(repo, scope)
    systems = {item["system"] for item in records}
    if len(systems) != 1:
        raise BusinessRuleError("exact ticket has ambiguous machine rule systems")
    system = next(iter(systems))
    active = [item for item in records if item["invalidated_at"] is None]
    if not active or len(active) > MAX_RULES_PER_TICKET:
        raise BusinessRuleError("exact ticket machine rules are invalid, stale, or exceed the rule bound")
    active_rule_ids = [item["rule_id"] for item in active]
    if len(set(active_rule_ids)) != len(active_rule_ids):
        raise BusinessRuleError("exact ticket has duplicate active approvals for one knowledge rule")
    if allowed_paths is None:
        raise BusinessRuleError("machine rule resolution requires the exact granted allowed_paths")
    allowed = _grant_paths(allowed_paths)
    current = knowledge.list_knowledge(repo, system=system, revision=pinned)
    facts_by_id = {item["id"]: item for item in current["facts"]}
    rules_by_id = {item["id"]: item for item in current["rules"]}
    plans: list[dict[str, Any]] = []
    for record in sorted(active, key=lambda item: item["id"]):
        rule = rules_by_id.get(record["rule_id"])
        fact = facts_by_id.get(record["fact_id"])
        if (
            rule is None or fact is None
            or rule.get("invalidated_at") is not None or fact.get("invalidated_at") is not None
            or rule.get("system") != system or fact.get("system") != system
            or rule.get("fact_id") != fact.get("id")
            or rule.get("reviewer") != record["reviewers"]["rule"]
            or fact.get("reviewer") != record["reviewers"]["fact"]
            or rule.get("origin_revision") != fact.get("revision")
            or record["revision"] != fact.get("revision")
            or record["origin"] != {
                "blob": fact.get("blob"), "path": fact.get("path"),
                "start_line": fact.get("start_line"), "end_line": fact.get("end_line"),
                "sha256": fact.get("evidence_sha256"),
            }
        ):
            raise BusinessRuleError("machine rule knowledge chain or operator provenance is stale")
        if (
            rule.get("freshness") != "current" or fact.get("freshness") != "current"
            or fact.get("validated_revision") != pinned
            or rule.get("validated_revision") != pinned
            or record["revision"] != pinned
        ):
            raise BusinessRuleError("machine rule knowledge is stale and requires explicit reapproval")
        required_paths = set(record["dependency_paths"]) | {record["origin"]["path"]}
        if not required_paths.issubset(allowed):
            raise BusinessRuleError("machine rule origin and all dependencies must be in the exact allowed path grant")
        _validate_paths_in_tree(repo, pinned, required_paths)
        try:
            evidence = knowledge.source_range(
                repo, pinned, record["origin"]["path"], record["origin"]["start_line"],
                record["origin"]["end_line"], expected_blob=record["origin"]["blob"],
            )
        except (knowledge.KnowledgeError, SourceError) as exc:
            raise BusinessRuleError("machine rule backing fact no longer matches pinned source") from exc
        if evidence.get("omission_reason") is not None or evidence.get("sha256") != record["origin"]["sha256"]:
            raise BusinessRuleError("machine rule backing fact hash or range is stale")
        changed = _changed_paths(repo, record["revision"], pinned)
        impacted = changed.intersection(set(record["dependency_paths"]) | {record["origin"]["path"]})
        if record["origin"]["path"] in changed:
            raise BusinessRuleError("machine rule backing fact changed and requires explicit reapproval")
        plans.append(_public_plan(record, pinned, changed))
    return plans


def impact(
    repo: Repository, issue: dict[str, Any], revision: str
) -> list[dict[str, Any]]:
    """Show pinned-diff impact for exact ticket bindings, including stale ones."""
    pinned = _full_revision(repo, revision)
    scope = _issue_scope(issue)
    records = [item for item in _read_bindings(repo) if item["scope"] == scope]
    if not records:
        return []
    _assert_repository(repo, scope)
    systems = {item["system"] for item in records}
    if len(systems) != 1:
        raise BusinessRuleError("exact ticket has ambiguous machine rule systems")
    current = knowledge.list_knowledge(repo, system=next(iter(systems)), revision=pinned)
    current_ids = {item["id"] for item in current["facts"] + current["rules"]}
    stale_ids = {item["id"] for item in current["stale_facts"] + current["stale_rules"]}
    if len(records) > MAX_RULES_PER_TICKET * 4:
        raise BusinessRuleError("exact ticket machine rule history exceeds its inspection bound")
    result = []
    for record in sorted(records, key=lambda item: item["id"]):
        changed = _changed_paths(repo, record["revision"], pinned)
        dependencies_changed = sorted(changed.intersection(record["dependency_paths"]))
        backing_changed = record["origin"]["path"] in changed
        knowledge_current = record["rule_id"] in current_ids and record["fact_id"] in current_ids
        knowledge_stale = record["rule_id"] in stale_ids or record["fact_id"] in stale_ids
        status = (
            "invalidated" if record["invalidated_at"] is not None
            else "current" if knowledge_current and record["revision"] == pinned
            else "stale_knowledge" if knowledge_stale or not knowledge_current
            else "revision_changed"
        )
        result.append({
            "binding_id": record["id"],
            "system": record["system"],
            "rule_id": record["rule_id"],
            "fact_id": record["fact_id"],
            "revision": record["revision"],
            "pinned_revision": pinned,
            "status": status,
            "changed_dependency_paths": dependencies_changed,
            "backing_fact_path": record["origin"]["path"],
            "backing_fact_changed": backing_changed,
        })
    return result


def plan_digest(plan: dict[str, Any]) -> str:
    """Hash the exact public plan to bind observation summaries to its IDs."""
    if not isinstance(plan, dict):
        raise BusinessRuleError("business rule plan must be an object")
    return _sha256({key: value for key, value in plan.items() if key != "plan_digest"})


def _validate_public_plan(plan: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    keys = {
        "schema_version", "binding_id", "approval_generation", "scope", "binding",
        "predicate", "acceptance", "expectation_sha256", "cases", "affected_paths",
    }
    if not isinstance(plan, dict) or set(plan) != keys:
        raise BusinessRuleError("business rule plan schema is invalid")
    if type(plan.get("schema_version")) is not int or plan["schema_version"] != 1:
        raise BusinessRuleError("business rule plan version is invalid")
    scope = plan.get("scope")
    if not isinstance(scope, dict) or set(scope) != {
        "repository", "issue_number", "canonical_url", "system", "revision",
    }:
        raise BusinessRuleError("business rule ticket scope is invalid")
    repository = scope.get("repository")
    number = scope.get("issue_number")
    system = scope.get("system")
    revision = scope.get("revision")
    if (
        not isinstance(repository, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repository) is None
        or type(number) is not int or not 1 <= number <= 2_147_483_647
        or scope.get("canonical_url") != f"https://github.com/{repository}/issues/{number}"
        or not isinstance(system, str) or not knowledge._SYSTEM_RE.fullmatch(system)
        or not isinstance(revision, str) or not knowledge._OID_RE.fullmatch(revision)
    ):
        raise BusinessRuleError("business rule ticket scope is malformed")
    binding = plan.get("binding")
    if not isinstance(binding, dict) or set(binding) != {
        "knowledge_id", "rule_id", "fact_id", "reviewers", "origin", "dependency_paths",
    }:
        raise BusinessRuleError("business rule knowledge binding is malformed")
    if (
        binding.get("knowledge_id") != binding.get("rule_id")
        or not isinstance(binding.get("rule_id"), str) or not _RULE_ID_RE.fullmatch(binding["rule_id"])
        or not isinstance(binding.get("fact_id"), str) or not _FACT_ID_RE.fullmatch(binding["fact_id"])
    ):
        raise BusinessRuleError("business rule knowledge IDs are invalid")
    reviewers = binding.get("reviewers")
    if (
        not isinstance(reviewers, dict) or set(reviewers) != {"operator", "rule", "fact"}
        or any(not isinstance(value, str) or not knowledge._REVIEWER_RE.fullmatch(value) for value in reviewers.values())
    ):
        raise BusinessRuleError("business rule reviewer provenance is invalid")
    origin = binding.get("origin")
    if not isinstance(origin, dict) or set(origin) != {"blob", "path", "start_line", "end_line", "sha256"}:
        raise BusinessRuleError("business rule source provenance is malformed")
    if (
        not isinstance(origin.get("blob"), str) or not knowledge._OID_RE.fullmatch(origin["blob"])
        or _path(origin.get("path"), "origin.path") != origin.get("path")
        or type(origin.get("start_line")) is not int or type(origin.get("end_line")) is not int
        or not 1 <= origin["start_line"] <= origin["end_line"] <= 4_001
        or not isinstance(origin.get("sha256"), str) or not _SHA256_RE.fullmatch(origin["sha256"])
    ):
        raise BusinessRuleError("business rule source provenance is invalid")
    dependencies = _paths(binding.get("dependency_paths"), "dependency_paths")
    if dependencies != binding.get("dependency_paths"):
        raise BusinessRuleError("business rule dependency paths are not canonical")
    predicate = _predicate(plan.get("predicate"))
    if predicate != plan["predicate"]:
        raise BusinessRuleError("business rule predicate is not canonical")
    expectation_sha256 = plan.get("expectation_sha256")
    if (
        not isinstance(expectation_sha256, str)
        or not _SHA256_RE.fullmatch(expectation_sha256)
        or expectation_sha256 != _expectation_sha256(predicate)
    ):
        raise BusinessRuleError("business rule private expectations do not match the approved digest")
    acceptance = plan.get("acceptance")
    if not isinstance(acceptance, dict) or set(acceptance) != {"check_id", "recipe_sha256"}:
        raise BusinessRuleError("business rule acceptance identity is invalid")
    if (
        not isinstance(acceptance.get("check_id"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", acceptance["check_id"]) is None
        or not isinstance(acceptance.get("recipe_sha256"), str)
        or not _SHA256_RE.fullmatch(acceptance["recipe_sha256"])
    ):
        raise BusinessRuleError("business rule acceptance identity is malformed")
    cases = _make_cases(predicate)
    if plan.get("cases") != cases:
        raise BusinessRuleError("business rule deterministic cases were changed")
    affected = plan.get("affected_paths")
    if (
        not isinstance(affected, list)
        or any(not isinstance(value, str) for value in affected)
        or (isinstance(affected, list) and all(isinstance(value, str) for value in affected)
            and affected != sorted(set(affected)))
        or any(_path(value, "affected_paths") != value for value in affected)
        or not set(affected).issubset(set(dependencies) | {origin["path"]})
    ):
        raise BusinessRuleError("business rule affected path projection is invalid")
    generation = plan.get("approval_generation")
    if type(generation) is not int or generation < 1:
        raise BusinessRuleError("business rule approval generation is invalid")
    record_payload = {
        "scope": {key: scope[key] for key in ("repository", "issue_number", "canonical_url")},
        "system": system,
        "knowledge_id": binding["knowledge_id"],
        "rule_id": binding["rule_id"],
        "fact_id": binding["fact_id"],
        "reviewers": reviewers,
        "origin": origin,
        "dependency_paths": dependencies,
        "predicate": predicate,
        "acceptance": acceptance,
        "expectation_sha256": expectation_sha256,
        "revision": revision,
        "approved": True,
        "generation": generation,
    }
    expected_id = "machine-rule:" + _sha256(record_payload)
    if plan.get("binding_id") != expected_id:
        raise BusinessRuleError("business rule plan no longer matches its private approval ID")
    return predicate, cases


def _expected(amount: Any, predicate: dict[str, Any]) -> dict[str, Any]:
    return _expected_state(amount, predicate, [])


def _expected_state(
    amount: Any, predicate: dict[str, Any], initial_ledger: list[int],
) -> dict[str, Any]:
    if (
        not isinstance(initial_ledger, list)
        or len(initial_ledger) > MAX_INITIAL_LEDGER_ENTRIES
        or any(type(value) is not int or not 0 <= value <= MAX_MINOR_UNITS for value in initial_ledger)
        or sum(initial_ledger) > MAX_MINOR_UNITS
    ):
        raise BusinessRuleError("host oracle initial ledger is invalid")
    valid = type(amount) is int and predicate["min_minor"] <= amount <= predicate["max_minor"]
    accepted = bool(valid and amount <= predicate["limit_minor"])
    ledger = list(initial_ledger)
    if accepted:
        ledger.append(amount)
    return {"accepted": accepted, "ledger": ledger, "total_minor": sum(ledger)}


def _parse_observer_output(raw: Any, cases: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if (
        not isinstance(raw, dict) or set(raw) != {"schema_version", "cases"}
        or type(raw.get("schema_version")) is not int or raw.get("schema_version") != 1
    ):
        raise BusinessRuleError("operator acceptance observer returned an invalid result schema")
    observed = raw.get("cases")
    if not isinstance(observed, list) or len(observed) != len(cases):
        raise BusinessRuleError("operator acceptance observer returned an incomplete case set")
    expected_ids = [item["case_id"] for item in cases]
    by_id: dict[str, dict[str, Any]] = {}
    for item in observed:
        if not isinstance(item, dict) or set(item) != {"case_id", "accepted", "ledger", "total_minor"}:
            raise BusinessRuleError("operator acceptance observer case result is malformed")
        identifier = item.get("case_id")
        accepted = item.get("accepted")
        ledger = item.get("ledger")
        total = item.get("total_minor")
        if (
            not isinstance(identifier, str) or identifier not in expected_ids or identifier in by_id
            or type(accepted) is not bool
            or not isinstance(ledger, list) or len(ledger) > MAX_INITIAL_LEDGER_ENTRIES + 1
            or any(type(value) is not int or not 0 <= value <= MAX_MINOR_UNITS for value in ledger)
            or type(total) is not int or not 0 <= total <= MAX_MINOR_UNITS
            or total != sum(ledger)
        ):
            raise BusinessRuleError("operator acceptance observer returned out-of-bound state")
        by_id[identifier] = {"accepted": accepted, "ledger": list(ledger), "total_minor": total}
    if set(by_id) != set(expected_ids):
        raise BusinessRuleError("operator acceptance observer case IDs do not match generated cases")
    return by_id


def verify(deployment: Any, recipe: dict[str, Any], plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Observe a frozen acceptance check and compare its real state to host expectations."""
    predicate, cases = _validate_public_plan(plan)
    digest = plan_digest(plan)
    binding = plan.get("binding")
    acceptance = plan.get("acceptance")
    try:
        normalized, recipe_sha256 = _recipe(recipe, acceptance.get("check_id"))
    except preview.PreviewError as exc:
        raise BusinessRuleError("operator acceptance recipe is invalid") from exc
    if recipe_sha256 != acceptance.get("recipe_sha256"):
        raise BusinessRuleError("operator acceptance recipe changed since approval")
    deployed_recipe = getattr(deployment, "recipe", None)
    if deployed_recipe is not None:
        try:
            deployed_normalized = preview.normalize_recipe(deployed_recipe)
        except preview.PreviewError as exc:
            raise BusinessRuleError("Docker deployment recipe is invalid") from exc
        deployed_image = deployed_normalized["image"]
        approved_without_image = dict(normalized)
        deployed_without_image = dict(deployed_normalized)
        approved_without_image.pop("image")
        deployed_without_image.pop("image")
        runtime_image_id = getattr(deployment, "image_id", None)
        if (
            deployed_without_image != approved_without_image
            or not isinstance(runtime_image_id, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_image_id) is None
            or deployed_image not in {normalized["image"], runtime_image_id}
            or runtime_image_id != deployed_image
        ):
            raise BusinessRuleError("Docker deployment does not use the approved frozen recipe")
    observer = getattr(deployment, "run_business_rule_observer", None)
    if not callable(observer):
        raise BusinessRuleError("Docker deployment does not expose the frozen business rule observer")
    observer_cases = _observer_cases(predicate)
    observed_raw = observer(acceptance["check_id"], observer_cases)
    if (
        not isinstance(observed_raw, dict)
        or observed_raw.get("returncode") != 0
        or observed_raw.get("timed_out") is not False
        or observed_raw.get("stdout_truncated") is True
        or not isinstance(observed_raw.get("stdout"), str)
        or len(observed_raw["stdout"].encode("utf-8", "strict")) > MAX_OBSERVER_OUTPUT_BYTES
    ):
        raise BusinessRuleError("operator acceptance observer did not return bounded successful output")
    try:
        parsed = json.loads(
            observed_raw["stdout"], object_pairs_hook=sources._object_without_duplicates,
        )
    except (ValueError, UnicodeError, TypeError) as exc:
        raise BusinessRuleError("operator acceptance observer output is not strict JSON") from exc
    observed = _parse_observer_output(parsed, observer_cases)
    summaries = []
    for case in observer_cases:
        expected = _expected_state(case["amount_minor"], predicate, case["initial_ledger"])
        actual = observed[case["case_id"]]
        accepted_match = actual["accepted"] is expected["accepted"]
        state_match = actual["ledger"] == expected["ledger"] and actual["total_minor"] == expected["total_minor"]
        summaries.append({
            "case_id": case["case_id"], "accepted_match": accepted_match,
            "state_match": state_match, "matched": accepted_match and state_match,
        })
    summary = {
        "schema_version": 1,
        "binding_id": plan["binding_id"],
        "knowledge_id": binding.get("knowledge_id"),
        "rule_id": binding.get("rule_id"),
        "fact_id": binding.get("fact_id"),
        "check_id": acceptance["check_id"],
        "recipe_sha256": recipe_sha256,
        "plan_digest": digest,
        "passed": all(item["matched"] for item in summaries),
        "case_summaries": summaries,
    }
    return [summary]
