"""Pinned self-host grants for narrowly scoped factory changes.

Grant files are explicit operator inputs. They are read once from a protected,
external regular file and converted to a path-free record suitable for durable
run state. The package fingerprint binds work to the currently installed
factory runner rather than to code inside the target checkout.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import sources, storage


_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ISSUE_RE = re.compile(r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)#(?P<number>[1-9][0-9]*)\Z")
_ISSUE_URL_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)/issues/(?P<number>[1-9][0-9]*)\Z"
)
_MAX_GRANT_BYTES = 16_384
_MAX_GRANT_PATHS = 12
_MAX_PATH_BYTES = 1_024
_MAX_COMPONENT_BYTES = 255
_MAX_PATH_DEPTH = 64
_MAX_RUNNER_FILE_BYTES = 2 * 1024 * 1024
_MAX_RUNNER_BYTES = 16 * 1024 * 1024
_GRANT_KEYS = {
    "schema_version",
    "repo_root",
    "git_common_dir",
    "base_revision",
    "issue",
    "issue_sha256",
    "paths",
    "runner_sha256",
    "recipe_sha256",
    "image_id",
}
_RECORD_KEYS = {
    "schema_version",
    "repo_sha256",
    "grant_sha256",
    "base_revision",
    "issue",
    "issue_sha256",
    "paths",
    "runner_sha256",
    "recipe_sha256",
    "image_id",
}
_AGENT_CONTROL_NAMES = {"agent.md", "agents.md", "claude.md", "codex.md", "gemini.md"}
SELF_HOST_POLICY_VERSION = 1
_EXECUTION_MODULE_NAMES = (
    "agents",
    "branch",
    "business_rules",
    "clarification",
    "cli",
    "codekb",
    "codekb_draft",
    "conditions",
    "expectations",
    "improvements",
    "interventions",
    "knowledge_trace",
    "retrospective",
    "split_trace",
    "delivery",
    "domain_knowledge",
    "issue_refine",
    "evidence_learning",
    "events",
    "issue_intake",
    "knowledge",
    "preview",
    "pr_status",
    "publish",
    "queue_dispatch",
    "risk",
    "retry_policy",
    "runtime_auth",
    "runtime_profile",
    "scaffold",
    "sources",
    "state",
    "storage",
    "workflow",
)
_EXECUTION_MODULE_PATHS = {
    f"plugins/factory/factory/{name}.py" for name in _EXECUTION_MODULE_NAMES
}
_PROTECTED_MODULE_PATHS = _EXECUTION_MODULE_PATHS
_RUNTIME_SOURCE_FILES = frozenset(
    {
        "factory/__init__.py",
        "factory/__main__.py",
        "factory/agents.py",
        "factory/branch.py",
        "factory/business_rules.py",
        "factory/clarification.py",
        "factory/cli.py",
        "factory/codekb.py",
        "factory/codekb_draft.py",
        "factory/conditions.py",
        "factory/expectations.py",
        "factory/improvements.py",
        "factory/interventions.py",
        "factory/knowledge_trace.py",
        "factory/retrospective.py",
        "factory/split_trace.py",
        "factory/delivery.py",
        "factory/domain_knowledge.py",
        "factory/issue_refine.py",
        "factory/evidence_learning.py",
        "factory/events.py",
        "factory/issue_intake.py",
        "factory/knowledge.py",
        "factory/preview.py",
        "factory/pr_status.py",
        "factory/publish.py",
        "factory/queue_dispatch.py",
        "factory/risk.py",
        "factory/retry_policy.py",
        "factory/runtime_auth.py",
        "factory/runtime_profile.py",
        "factory/scaffold.py",
        "factory/self_host.py",
        "factory/sources.py",
        "factory/state.py",
        "factory/storage.py",
        "factory/workflow.py",
    }
)
_RUNTIME_EXECUTABLE_FILES = frozenset({"plugin.json", "launcher/factory"})
_ORDINARY_PATHS = frozenset(
    {
        "README.md",
        "docs/acceptance.md",
        "docs/business-rules.md",
        "docs/codekb.md",
        "docs/acceptance-evidence.md",
        "docs/compatibility.md",
        "docs/decisions/adoption-pstack-takt.md",
        "docs/entry-points.md",
        "docs/features-ja.md",
        "docs/features.md",
        "docs/principles-ja.md",
        "docs/principles.md",
        "docs/reference-ja.md",
        "docs/reference.md",
        "docs/run-history.md",
        "docs/run-review.md",
        "docs/traceability.md",
        "docs/delivery.md",
        "docs/evidence-learning.md",
        "docs/issue-intake.md",
        "docs/software-factory-definition.md",
        "docs/operator-tools.md",
        "docs/packaging.md",
        "docs/release-versioning.md",
        "docs/runtime-controls.md",
        "docs/self-host-migration.md",
        "docs/self-hosting.md",
        "docs/source-tools.md",
        "docs/domain-workflow.md",
        "docs/verification.md",
    }
)
_VERIFICATION_PATHS = frozenset(
    {
        "docs/evaluation.md",
        "docs/change-risk.md",
        "docs/clarification.md",
        "docs/issue-coverage.md",
        "docs/lean.md",
        "docs/lean-and-dafny.md",
        "docs/local-ci-contract.md",
        "formal/OrderInvariant.lean",
        "formal/OrderModel.lean",
        "formal/BusinessRules.lean",
        "formal/ChangeRisk.lean",
        "formal/RecipeApproval.lean",
        "formal/ReviewVerdicts.lean",
        "formal/StageGate.lean",
        "formal/SelfHostPolicy.lean",
        "formal/runtime_order_model.py",
        "formal/self_host_policy_vectors.json",
        "tests/fixtures/factory_evaluation_cases.json",
        "tests/fixtures/factory_issue_template_cases.json",
        "tests/fixtures/factory_review_quality_cases.json",
        "tests/fixtures/factory_skill_cases.json",
        "tests/test_acceptance_contract.py",
        "tests/test_agents.py",
        "tests/test_analysis_evidence_retry.py",
        "tests/test_analysis_full_source.py",
        "tests/test_baseline_comparison.py",
        "tests/test_business_rules.py",
        "tests/test_business_workflow.py",
        "tests/test_change_risk.py",
        "tests/test_clarification.py",
        "tests/test_branch.py",
        "tests/test_cli.py",
        "tests/test_codekb.py",
        "tests/test_codekb_draft.py",
        "tests/test_storage.py",
        "tests/test_scaffold.py",
        "tests/test_conditions.py",
        "tests/test_expectations.py",
        "tests/test_improvements.py",
        "tests/test_interventions.py",
        "tests/test_knowledge_trace.py",
        "tests/test_retrospective.py",
        "tests/test_split_trace.py",
        "tests/test_mutation_check.py",
        "tests/test_receipt_recovery.py",
        "tests/test_rejected_candidate.py",
        "tests/test_implement_evidence_retry.py",
        "tests/test_delivery.py",
        "tests/test_domain_cli.py",
        "tests/test_domain_knowledge.py",
        "tests/test_issue_refine.py",
        "tests/test_end_to_end.py",
        "tests/test_events.py",
        "tests/test_evidence_learning.py",
        "tests/test_factory_eval.py",
        "tests/test_factory_review_eval.py",
        "tests/test_factory_issue_template.py",
        "tests/test_local_ci_contract.py",
        "tests/test_factory_package_smoke.py",
        "tests/test_factory_skill_cases.py",
        "tests/test_failure_classification.py",
        "tests/test_issue_contract.py",
        "tests/test_issue_intake.py",
        "tests/test_issue_scope_workflow.py",
        "tests/test_lean.py",
        "tests/test_media_assets.py",
        "tests/test_operator_scripts.py",
        "tests/test_parallel_review_runs.py",
        "tests/test_package_factory.py",
        "tests/test_preview.py",
        "tests/test_pr_status.py",
        "tests/test_publish.py",
        "tests/test_queue_dispatch.py",
        "tests/test_recipe_approval.py",
        "tests/test_risk_approval.py",
        "tests/test_recovery_cli.py",
        "tests/test_repository_test.py",
        "tests/test_retry_policy.py",
        "tests/test_attempt_records.py",
        "tests/test_auto_repair.py",
        "tests/test_review_attempt_history.py",
        "tests/test_review_reasons.py",
        "tests/test_runtime_auth.py",
        "tests/test_runtime_controls.py",
        "tests/test_runtime_operator_cli.py",
        "tests/test_runtime_profile.py",
        "tests/test_self_host_policy.py",
        "tests/test_self_host_runner.py",
        "tests/test_source_knowledge.py",
        "tests/test_source_workflow.py",
        "tests/test_sources.py",
        "tests/test_state.py",
        "tests/test_verification_recovery.py",
        "tests/test_verify_diagnostics.py",
        "tests/test_worker_refusal.py",
        "tests/test_workflow.py",
        "tests/test_workflow_definition.py",
        "tests/test_workspace_checks.py",
        "tests/test_workspace_read.py",
    }
)
# Inventory training material and the operator smoke test without granting
# self-host access to either.
_UNGRANTABLE_PATHS = frozenset(
    {
        "docs/prototype-to-production/README.md",
        "docs/prototype-to-production/field-master-lab.zip",
        "docs/prototype-to-production/field-master-lab/README.md",
        "docs/prototype-to-production/field-master-lab/candidate/logic.py",
        "docs/prototype-to-production/field-master-lab/candidate/test_logic.py",
        "docs/prototype-to-production/field-master-lab/check_sample.py",
        "docs/prototype-to-production/field-master-lab/draft.md",
        "docs/prototype-to-production/field-master-lab/field-master/logic.py",
        "docs/prototype-to-production/field-master-lab/field-master/test_logic.py",
        "docs/prototype-to-production/field-master-lab/issue.json",
        "docs/prototype-to-production/field-master-lab/knowledge.md",
        "docs/prototype-to-production/field-master-lab/prototype/demo.py",
        "docs/prototype-to-production/field-master-lab/prototype/logic.py",
        "docs/prototype-to-production/field-master-lab/recipe.json",
        "docs/prototype-to-production/field-master-lab/test_check_sample.py",
        "docs/prototype-to-production/guide.html",
        "docs/prototype-to-production/guide.pdf",
        "docs/prototype-to-production/verification.md",
        "tests/test_operator_smoke.py",
    }
)
# The license terms are chosen by a person, never by a self-host grant.
_LICENSE_PATHS = frozenset({"LICENSE", "plugins/factory/LICENSE"})
_SELF_HOST_PATH_CLASSES = {
    **{path: "execution" for path in _EXECUTION_MODULE_PATHS},
    **{path: "ordinary" for path in _ORDINARY_PATHS},
    **{path: "verification" for path in _VERIFICATION_PATHS},
    **{path: "ungrantable" for path in _UNGRANTABLE_PATHS | _LICENSE_PATHS},
}
_IGNORABLE_CONTROL_CHARACTERS = {"\u200b", "\u200c", "\u200d", "\ufeff", "\u2060"}
_DENIED_COMPONENT_NAMES = {
    ".agents",
    ".buildkite",
    ".claude",
    ".claude-plugin",
    ".codex",
    ".circleci",
    ".cursor",
    ".dockerignore",
    ".devcontainer",
    ".fleet",
    ".gitlab",
    ".gitconfig",
    ".gitattributes",
    ".github",
    ".gitmodules",
    ".husky",
    ".idea",
    ".jenkins",
    ".mcp.json",
    ".omc",
    ".pre-commit-config.yaml",
    ".teamcity",
    ".vscode",
    ".zed",
    "agent.md",
    "agents.md",
    "azure-pipelines.yml",
    "bitbucket-pipelines.yml",
    "buildkite.yml",
    "build.gradle",
    "build.gradle.kts",
    "build",
    "build.xml",
    "claude.md",
    "claude.local.md",
    "ci",
    "cmakelists.txt",
    "conftest.py",
    "containerfile",
    "copilot-instructions.md",
    "cargo.toml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "dockerfile",
    "devcontainer.json",
    "gradle.properties",
    "gemini.md",
    "jenkinsfile",
    "lakefile.lean",
    "lakefile.toml",
    "lean-toolchain",
    "makefile",
    "marketplace.json",
    "marketplace.yaml",
    "marketplace.yml",
    "mypy.ini",
    "noxfile.py",
    "package-lock.json",
    "package.json",
    "package_factory.py",
    "pipfile",
    "pipfile.lock",
    "pom.xml",
    "plugin.json",
    "pyproject.toml",
    "pytest.ini",
    "requirements-dev.txt",
    "requirements.txt",
    "ruff.toml",
    "rust-toolchain",
    "rust-toolchain.toml",
    "self_host.py",
    "setup.cfg",
    "setup.py",
    "sitecustomize.py",
    "tasks.json",
    "tox.ini",
    "uv.lock",
    "usercustomize.py",
}
_DENIED_AGENT_DIRS = {
    ".agents",
    ".claude",
    ".claude-plugin",
    ".codex",
    ".cursor",
    ".omc",
    ".vscode",
    ".idea",
    ".devcontainer",
    ".husky",
}
_SHORT_NAME_ALIAS_RE = re.compile(r"(?i)\.?[A-Z0-9_-]{1,6}~[1-9][0-9]*(?:\.[A-Z0-9_-]{1,3})?\Z")
_DENIED_PATH_NAMES = {
    ".gitattributes",
    ".gitconfig",
    ".gitignore",
    ".gitmodules",
    ".pre-commit-config.yaml",
    "marketplace.json",
    "marketplace.yaml",
    "marketplace.yml",
    "mypy.ini",
    "package_factory.py",
    "plugin.json",
    "pyproject.toml",
    "pytest.ini",
    "ruff.toml",
    "self_host.py",
    "setup.cfg",
    "tox.ini",
}


class SelfHostError(ValueError):
    """Raised when a self-host grant or a bound run fails validation."""


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise SelfHostError("Value cannot be represented as canonical JSON") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _reject_constant(_value: str) -> None:
    raise SelfHostError("Grant JSON contains a non-finite number")


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise SelfHostError("Grant JSON contains a duplicate object key")
        value[key] = item
    return value


def _parse_json(raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8", "strict")
        value = json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelfHostError("Grant is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise SelfHostError("Grant must be a JSON object")
    return value


def _revision(value: Any, label: str = "base_revision") -> str:
    if not isinstance(value, str) or not _OID_RE.fullmatch(value):
        raise SelfHostError(f"{label} must be a lowercase full Git object ID")
    return value


def _sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise SelfHostError(f"{label} must be a lowercase SHA-256 digest")
    return value


def _canonical_issue(value: Any) -> str:
    if not isinstance(value, str):
        raise SelfHostError("issue must be a canonical owner/repo#N string")
    match = _ISSUE_RE.fullmatch(value)
    if match is None:
        raise SelfHostError("issue must be a canonical owner/repo#N string")
    number = int(match.group("number"))
    if number > 2_147_483_647 or str(number) != match.group("number"):
        raise SelfHostError("issue number must be a canonical positive 32-bit integer")
    return value


def _control_component_key(component: str) -> str:
    visible = "".join(char for char in component if char not in _IGNORABLE_CONTROL_CHARACTERS)
    normalized = unicodedata.normalize("NFC", visible)
    return unicodedata.normalize("NFC", normalized.casefold())


def _path_key(component: str) -> str:
    return _control_component_key(component)


def _hard_deny_reason(path: str) -> str | None:
    if not isinstance(path, str) or not sources._safe_relative_path(path):
        return "invalid_relative_path"
    if path == "README-ja.md":
        return "localized_root_policy_document"
    if sources.edit_control_path_reason(path) is not None:
        return "agent_or_integration_control_path"
    if sources._is_sensitive_path(path):
        return "sensitive_path"
    components = [_control_component_key(part) for part in path.split("/")]
    if any(_SHORT_NAME_ALIAS_RE.fullmatch(part) for part in components):
        return "windows_short_name_alias"
    if components[0] in {"codekb", ".dark-factory"}:
        return "generated_graph_metadata"
    if any(part == "__pycache__" for part in components) or components[-1].endswith((".pyc", ".pyo")):
        return "python_bytecode"
    for index, part in enumerate(components):
        if part == ".git" or (part.startswith(".git") and part != ".gitignore"):
            return "git_control_path"
        if part in _DENIED_AGENT_DIRS or part in _AGENT_CONTROL_NAMES:
            return "agent_control_path"
        if part in _DENIED_COMPONENT_NAMES or part in _DENIED_PATH_NAMES:
            return "build_or_distribution_control_path"
        if part in {".travis.yml", ".gitlab-ci.yml", ".drone.yml", "appveyor.yml", "jenkinsfile"}:
            return "ci_control_path"
        if part == ".gitignore" and index != len(components) - 1:
            return "git_control_path"
    plugin_prefix = components[:2] == ["plugins", "factory"]
    if plugin_prefix and path in {
        "plugins/factory/launcher/factory",
        "plugins/factory/factory/__init__.py",
        "plugins/factory/factory/__main__.py",
    }:
        return "factory_entrypoint_or_launcher"
    if plugin_prefix and len(components) >= 3 and components[2] == "skills":
        return "factory_agent_instruction"
    if components[0] in {"scripts", "examples"}:
        return "developer_or_executable_support_file"
    return None


def classify_self_host_path(path: str) -> str:
    """Return the versioned positive classification used by self-host grants.

    The path is never rewritten. Exact, case-sensitive allow entries are
    compared after hard-deny checks; unknown paths remain ungrantable.
    """
    if _hard_deny_reason(path) is not None:
        return "hard_deny"
    classification = _SELF_HOST_PATH_CLASSES.get(path)
    if classification is not None:
        return classification
    components = path.split("/") if isinstance(path, str) else []
    if len(components) >= 2 and [_control_component_key(part) for part in components[:2]] == [
        "plugins",
        "factory",
    ]:
        return "unknown"
    return "unknown"


def self_host_scope_allowed(paths: Any) -> bool:
    """Return whether classified paths may share one self-host grant."""
    if not isinstance(paths, list) or not paths:
        return False
    classifications = [classify_self_host_path(path) for path in paths]
    allowed = {"ordinary", "execution", "verification"}
    if any(item not in allowed for item in classifications):
        return False
    return not ("execution" in classifications and "verification" in classifications)


def hard_denied_path(path: str) -> bool:
    """Apply explicit control-path and active-plugin denials before grants."""
    if _hard_deny_reason(path) is not None:
        return True
    if classify_self_host_path(path) == "hard_deny":
        return True
    if isinstance(path, str):
        components = [_control_component_key(part) for part in path.split("/")]
        if components[:2] == ["plugins", "factory"]:
            return classify_self_host_path(path) != "execution"
    return False


def _validate_path(path: Any) -> str:
    if not isinstance(path, str) or not sources._safe_relative_path(path):
        raise SelfHostError("Grant paths must be safe repository-relative paths")
    try:
        encoded = path.encode("utf-8", "strict")
        sizes = [len(part.encode("utf-8", "strict")) for part in path.split("/")]
    except UnicodeEncodeError as exc:
        raise SelfHostError("Grant path is not valid UTF-8") from exc
    components = path.split("/")
    if len(encoded) > _MAX_PATH_BYTES or len(components) > _MAX_PATH_DEPTH:
        raise SelfHostError("Grant path exceeds repository path limits")
    if any(size > _MAX_COMPONENT_BYTES for size in sizes):
        raise SelfHostError("Grant path component exceeds repository path limits")
    if any(sources._windows_component_violations(part) for part in components):
        raise SelfHostError("Grant path is not Windows-compatible")
    if sources._is_sensitive_path(path):
        raise SelfHostError("Grant path is sensitive or credential-like")
    classification = classify_self_host_path(path)
    if classification == "hard_deny" or hard_denied_path(path):
        raise SelfHostError("Grant path targets a hard-denied control path")
    if classification in {"unknown", "ungrantable"}:
        raise SelfHostError("Grant path is not in the versioned self-host path policy")
    return path


def _paths(value: Any, *, allow_mixed_classes_for_status: bool = False) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > _MAX_GRANT_PATHS:
        raise SelfHostError(f"paths must contain 1 to {_MAX_GRANT_PATHS} exact paths")
    paths = [_validate_path(path) for path in value]
    if len(set(paths)) != len(paths):
        raise SelfHostError("Grant paths must be unique")
    sibling_names: dict[tuple[str, str], str] = {}
    for path in paths:
        parent = ""
        for component in path.split("/"):
            key = (parent, _path_key(component))
            previous = sibling_names.get(key)
            if previous is not None and previous != component:
                raise SelfHostError("Grant paths contain a case or Unicode-normalization collision")
            sibling_names[key] = component
            parent = f"{parent}/{_path_key(component)}"
    path_set = set(paths)
    for path in paths:
        components = path.split("/")
        for index in range(1, len(components)):
            if "/".join(components[:index]) in path_set:
                raise SelfHostError("Grant paths contain a file/directory collision")
    if not self_host_scope_allowed(paths):
        classes = {classify_self_host_path(path) for path in paths}
        if (
            "execution" in classes
            and "verification" in classes
            and not allow_mixed_classes_for_status
        ):
            raise SelfHostError("Execution and independent verification paths cannot share one grant")
        if not (
            allow_mixed_classes_for_status
            and "execution" in classes
            and "verification" in classes
        ):
            raise SelfHostError("Grant paths are not allowed by the versioned self-host policy")
    return sorted(paths)


def _absolute_canonical_path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SelfHostError(f"{label} must be an absolute canonical path")
    candidate = Path(value)
    if not candidate.is_absolute():
        raise SelfHostError(f"{label} must be an absolute canonical path")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SelfHostError(f"{label} cannot be resolved") from exc
    if str(resolved) != value or not resolved.is_dir():
        raise SelfHostError(f"{label} must name an existing canonical directory")
    return resolved


def _outside(path: Path, protected: tuple[Path, ...], label: str) -> None:
    for root in protected:
        try:
            path.relative_to(root)
        except ValueError:
            continue
        raise SelfHostError(f"{label} must be outside the target repository and Git metadata")


def _protected(root: Path, common: Path) -> tuple[Path, ...]:
    main_root = storage.other_main_worktree(root)
    return (root, common, *([main_root] if main_root else []))


def _repository_identity(repo: Any) -> tuple[Path, Path, str]:
    from .sources import Repository

    if not isinstance(repo, Repository):
        raise SelfHostError("repo must be a Repository")
    try:
        root = Path(repo.root).resolve(strict=True)
        result = sources.git_run(root, "rev-parse", "--git-common-dir")
        common_text = result.stdout.decode("utf-8", "strict").strip()
        common = Path(common_text)
        if not common.is_absolute():
            common = root / common
        common = common.resolve(strict=True)
    except (OSError, RuntimeError, UnicodeDecodeError, sources.SourceError) as exc:
        raise SelfHostError("Cannot verify target repository identity") from exc
    identity = _digest({"repo_root": str(root), "git_common_dir": str(common)})
    return root, common, identity


def _runtime_root() -> Path:
    try:
        module = Path(__file__).resolve(strict=True)
        plugin_root = module.parent.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SelfHostError("Cannot resolve the active factory package") from exc
    if module.parent.name != "factory":
        raise SelfHostError("Active factory package has an unexpected layout")
    return plugin_root


def _runner_runtime_files(root: Path, *, isolated: bool) -> dict[str, bytes]:
    """Read the exact runtime inventory without accepting importable extras."""
    try:
        if root.is_symlink() or not root.is_dir():
            raise SelfHostError("Active factory package root must be a regular directory")
        for child in root.iterdir():
            if child.is_symlink():
                raise SelfHostError("Active factory package cannot contain symlinks")
            if child.is_file() and child.suffix.casefold() == ".py":
                raise SelfHostError("Active factory package root contains an unregistered Python shadow")

        module_dir = root / "factory"
        launcher_dir = root / "launcher"
        if module_dir.is_symlink() or launcher_dir.is_symlink():
            raise SelfHostError("Active factory runtime directories cannot be symlinks")
        if not module_dir.is_dir() or not launcher_dir.is_dir():
            raise SelfHostError("Active factory package has an incomplete runtime layout")
        expected_module_names = {Path(item).name for item in _RUNTIME_SOURCE_FILES}
        actual_module_names: set[str] = set()
        for child in module_dir.iterdir():
            if child.is_symlink():
                raise SelfHostError("Active factory runtime cannot contain symlinks")
            if child.is_dir() and child.name == "__pycache__" and not isolated:
                continue
            if not child.is_file() or child.name not in expected_module_names:
                raise SelfHostError("Active factory runtime contains an unregistered module or subpackage")
            actual_module_names.add(child.name)
        if actual_module_names != expected_module_names:
            raise SelfHostError("Active factory runtime module inventory is incomplete")
        launcher_names = set()
        for child in launcher_dir.iterdir():
            if child.is_symlink() or not child.is_file() or child.name != "factory":
                raise SelfHostError("Active factory launcher directory contains an unexpected file")
            launcher_names.add(child.name)
        if launcher_names != {"factory"}:
            raise SelfHostError("Active factory launcher is missing")

        files: dict[str, bytes] = {}
        relative_files = sorted(_RUNTIME_EXECUTABLE_FILES | _RUNTIME_SOURCE_FILES)
        total = 0
        for relative in relative_files:
            path = root / relative
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(root)
                before = resolved.stat()
                if path.is_symlink() or not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_RUNNER_FILE_BYTES:
                    raise SelfHostError("Active factory package contains a non-regular or oversized file")
                data = resolved.read_bytes()
                after = resolved.stat()
            except SelfHostError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise SelfHostError("Cannot read active factory package files") from exc
            if (
                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or len(data) != before.st_size
            ):
                raise SelfHostError("Active factory package changed while fingerprinting")
            total += len(data)
            if total > _MAX_RUNNER_BYTES:
                raise SelfHostError("Active factory package exceeds fingerprint byte limits")
            files[relative] = data
        return files
    except SelfHostError:
        raise
    except OSError as exc:
        raise SelfHostError("Cannot enumerate active factory runtime files") from exc


def runner_environment() -> dict[str, Any]:
    """Describe the operator-managed interpreter and isolation flags."""
    try:
        executable = str(Path(sys.executable).resolve(strict=True))
        root = _runtime_root()
        excluded = {root.resolve(strict=True), (root / "launcher").resolve(strict=True)}
        import_paths = []
        for entry in sys.path:
            resolved = Path(entry or ".").resolve(strict=False)
            if resolved not in excluded:
                import_paths.append(str(resolved))
    except (OSError, RuntimeError) as exc:
        raise SelfHostError("Cannot resolve the active Python interpreter or import path") from exc
    return {
        "executable": executable,
        "implementation": sys.implementation.name,
        "version": sys.version,
        "isolated": bool(sys.flags.isolated),
        "no_site": bool(sys.flags.no_site),
        "dont_write_bytecode": bool(sys.dont_write_bytecode),
        "sys_path": import_paths,
    }


def is_isolated_runner() -> bool:
    """Return whether the launcher installed its source-only isolated loader."""
    return bool(
        sys.flags.isolated
        and sys.flags.no_site
        and sys.flags.dont_write_bytecode
        and sys.dont_write_bytecode
        and getattr(sys, "_factory_trusted_runner_strict", False) is True
        and getattr(sys, "_factory_trusted_source_loader", None) is not None
        and isinstance(getattr(sys, "_factory_trusted_runner_files", None), dict)
    )


def runner_environment_summary() -> dict[str, Any]:
    """Return a safe identity record without emitting installation paths."""
    environment = runner_environment()
    return {
        "python_implementation": environment["implementation"],
        "python_version": environment["version"].split()[0],
        "isolated": environment["isolated"],
        "no_site": environment["no_site"],
        "dont_write_bytecode": environment["dont_write_bytecode"],
        "import_path_sha256": hashlib.sha256(_canonical_bytes(environment["sys_path"])).hexdigest(),
    }


def _validate_loaded_runner_modules(root: Path, files: dict[str, bytes], *, isolated: bool) -> None:
    expected_loader = getattr(sys, "_factory_trusted_source_loader", None)
    for name, module in tuple(sys.modules.items()):
        if name != "factory" and not name.startswith("factory."):
            continue
        if name == "factory":
            relative = "factory/__init__.py"
        else:
            module_name = name.removeprefix("factory.")
            if "." in module_name:
                raise SelfHostError("Active factory runtime loaded an unregistered subpackage")
            relative = f"factory/{module_name}.py"
        expected = root / relative
        expected_text = str(expected.resolve(strict=False))
        spec = getattr(module, "__spec__", None)
        if (
            relative not in files
            or getattr(module, "__file__", None) != expected_text
            or getattr(spec, "origin", None) != expected_text
        ):
            raise SelfHostError("Active factory module origin differs from the fingerprinted source")
        if isolated and (
            expected_loader is None
            or getattr(module, "__loader__", None) is not expected_loader
            or getattr(module, "__cached__", None) is not None
        ):
            raise SelfHostError("Active factory module did not load from the isolated source loader")


def runner_sha256() -> str:
    """Fingerprint active package metadata, launcher, and Python runtime bytes."""
    root = _runtime_root()
    isolated = bool(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    strict_scope = getattr(sys, "_factory_trusted_runner_strict", False) is True
    if isolated != strict_scope:
        raise SelfHostError("Runner fingerprint requires the isolated self-host boot context")
    files = _runner_runtime_files(root, isolated=strict_scope)
    _validate_loaded_runner_modules(root, files, isolated=isolated)
    if strict_scope:
        boot_files = getattr(sys, "_factory_trusted_runner_files", None)
        if not isinstance(boot_files, dict) or boot_files != files:
            raise SelfHostError("Active factory runtime differs from the isolated boot snapshot")
        expected_python = getattr(sys, "_factory_trusted_python", None)
        if expected_python != runner_environment():
            raise SelfHostError("Active Python runtime differs from the isolated boot snapshot")
    digest = hashlib.sha256()
    digest.update(b"dark-factory-self-host-runner-v2\0")
    digest.update(_canonical_bytes(runner_environment()))
    for relative_name, data in sorted(files.items()):
        relative = relative_name.encode("utf-8", "strict")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _grant_payload(value: dict[str, Any]) -> dict[str, Any]:
    if set(value) != _GRANT_KEYS:
        raise SelfHostError("Grant schema is invalid")
    version = value.get("schema_version")
    if type(version) is not int or version != 1:
        raise SelfHostError("Unsupported self-host grant schema version")
    repo_root = _absolute_canonical_path(value.get("repo_root"), "repo_root")
    common_dir = _absolute_canonical_path(value.get("git_common_dir"), "git_common_dir")
    return {
        "schema_version": 1,
        "repo_root": str(repo_root),
        "git_common_dir": str(common_dir),
        "base_revision": _revision(value.get("base_revision")),
        "issue": _canonical_issue(value.get("issue")),
        "issue_sha256": _sha256(value.get("issue_sha256"), "issue_sha256"),
        "paths": _paths(value.get("paths")),
        "runner_sha256": _sha256(value.get("runner_sha256"), "runner_sha256"),
        "recipe_sha256": _sha256(value.get("recipe_sha256"), "recipe_sha256"),
        "image_id": value.get("image_id"),
    }


def _validate_record(value: Any, *, allow_mixed_classes_for_status: bool) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _RECORD_KEYS:
        raise SelfHostError("Persisted self-host scope schema is invalid")
    version = value.get("schema_version")
    if type(version) is not int or version != 1:
        raise SelfHostError("Unsupported persisted self-host scope version")
    record = {
        "schema_version": 1,
        "repo_sha256": _sha256(value.get("repo_sha256"), "repo_sha256"),
        "grant_sha256": _sha256(value.get("grant_sha256"), "grant_sha256"),
        "base_revision": _revision(value.get("base_revision")),
        "issue": _canonical_issue(value.get("issue")),
        "issue_sha256": _sha256(value.get("issue_sha256"), "issue_sha256"),
        "paths": _paths(
            value.get("paths"),
            allow_mixed_classes_for_status=allow_mixed_classes_for_status,
        ),
        "runner_sha256": _sha256(value.get("runner_sha256"), "runner_sha256"),
        "recipe_sha256": _sha256(value.get("recipe_sha256"), "recipe_sha256"),
        "image_id": value.get("image_id"),
    }
    if not isinstance(record["image_id"], str) or not _IMAGE_ID_RE.fullmatch(record["image_id"]):
        raise SelfHostError("image_id must be a pinned sha256 Docker image identifier")
    return record


def validate_record(value: Any) -> dict[str, Any]:
    """Validate and return a copy of a path-free persisted grant record."""
    return _validate_record(value, allow_mixed_classes_for_status=False)


def validate_legacy_record_for_status(value: Any) -> dict[str, Any]:
    """Validate an old mixed-scope record for read-only history display only."""
    record = _validate_record(value, allow_mixed_classes_for_status=True)
    classes = {classify_self_host_path(path) for path in record["paths"]}
    if not {"execution", "verification"}.issubset(classes):
        raise SelfHostError("Persisted self-host scope is not a legacy mixed-scope record")
    return record


def issue_digest(issue: dict[str, Any], base_revision: str) -> str:
    """Bind an issue's canonical repository, number, title, body, and base."""
    base = _revision(base_revision)
    try:
        from .state import _issue_record, _nonempty_text

        normalized = _issue_record(issue)
        title = _nonempty_text(normalized.get("title"), "issue.title")
        body = normalized.get("body")
        if body is not None and not isinstance(body, str):
            raise SelfHostError("issue.body must be a string or null")
        url = normalized["url"]
    except SelfHostError:
        raise
    except Exception as exc:
        raise SelfHostError("Issue content cannot be validated") from exc
    match = _ISSUE_URL_RE.fullmatch(url)
    if match is None or match.group("number") != str(normalized["number"]):
        raise SelfHostError("Issue URL is not a canonical GitHub issue URL")
    canonical = {
        "base_revision": base,
        "issue": {
            "repository": f"{match.group('owner')}/{match.group('repo')}",
            "number": normalized["number"],
            "title": title,
            "body": body,
        },
    }
    return _digest(canonical)


def issue_reference(issue: dict[str, Any]) -> str:
    """Return the exact canonical owner/repo#N identity from a Store issue."""
    try:
        from .state import _issue_record

        normalized = _issue_record(issue)
    except Exception as exc:
        raise SelfHostError("Issue identity cannot be validated") from exc
    match = _ISSUE_URL_RE.fullmatch(normalized["url"])
    if match is None or match.group("number") != str(normalized["number"]):
        raise SelfHostError("Issue URL is not a canonical GitHub issue URL")
    return f"{match.group('owner')}/{match.group('repo')}#{normalized['number']}"


def recipe_digest(recipe: dict[str, Any]) -> str:
    """Return the existing workflow digest for its normalized preview recipe."""
    try:
        from .preview import normalize_recipe

        normalized = normalize_recipe(recipe)
    except Exception as exc:
        raise SelfHostError("Recipe cannot be normalized") from exc
    return _digest(normalized)


@dataclass(frozen=True)
class Grant:
    """An immutable in-memory grant pinned to one checkout and runner."""

    _repo_root: Path
    _common_dir: Path
    _repo_sha256: str
    _grant_sha256: str
    base_revision: str
    issue: str
    issue_sha256: str
    paths: tuple[str, ...]
    runner_sha256: str
    recipe_sha256: str
    image_id: str

    def record(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "repo_sha256": self._repo_sha256,
            "grant_sha256": self._grant_sha256,
            "base_revision": self.base_revision,
            "issue": self.issue,
            "issue_sha256": self.issue_sha256,
            "paths": list(self.paths),
            "runner_sha256": self.runner_sha256,
            "recipe_sha256": self.recipe_sha256,
            "image_id": self.image_id,
        }

    def check(self, repo: Any, revision: str) -> None:
        """Recheck checkout identity, base HEAD, scope, and active runner bytes."""
        try:
            validated_paths = _paths(list(self.paths))
        except (TypeError, SelfHostError) as exc:
            raise SelfHostError("Self-host grant path policy is invalid") from exc
        if tuple(validated_paths) != self.paths:
            raise SelfHostError("Self-host grant paths differ from the current exact path policy")
        root, common, identity = _repository_identity(repo)
        if root != self._repo_root or common != self._common_dir or identity != self._repo_sha256:
            raise SelfHostError("Target repository identity differs from the granted checkout")
        if revision != self.base_revision:
            raise SelfHostError("Requested revision differs from the granted base")
        if getattr(repo, "revision", None) != self.base_revision:
            raise SelfHostError("Repository snapshot differs from the granted base")
        try:
            live = sources.git_run(root, "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}")
            live_revision = live.stdout.decode("ascii", "strict").strip()
        except (sources.SourceError, UnicodeDecodeError) as exc:
            raise SelfHostError("Cannot verify live repository HEAD") from exc
        if live_revision != self.base_revision:
            raise SelfHostError("Live repository HEAD has moved from the granted base")
        runtime_root = _runtime_root()
        _outside(runtime_root, _protected(root, common), "Active factory package")
        if runner_sha256() != self.runner_sha256:
            raise SelfHostError("Active factory runner fingerprint differs from the grant")


def _read_grant(path: Path, repo_root: Path, common_dir: Path) -> bytes:
    if not hasattr(os, "geteuid"):
        raise SelfHostError("Platform cannot verify grant-file ownership")
    caller_uid = os.geteuid()
    try:
        if not path.is_absolute():
            raise SelfHostError("Grant path must be absolute")
        canonical = path.parent.resolve(strict=True) / path.name
        if path != Path(os.path.abspath(path)) or path != canonical:
            raise SelfHostError("Grant path must be canonical")
        main_root = storage.other_main_worktree(repo_root)
        _outside(canonical, (repo_root, common_dir, *([main_root] if main_root else [])), "Grant file")
        before_path = canonical.lstat()
        if stat.S_ISLNK(before_path.st_mode) or not stat.S_ISREG(before_path.st_mode):
            raise SelfHostError("Grant must be a regular non-symlink file")
        if before_path.st_uid != caller_uid or before_path.st_mode & 0o022:
            raise SelfHostError("Grant must be caller-owned and not group/world-writable")
        if not hasattr(os, "O_NOFOLLOW"):
            raise SelfHostError("Platform does not support no-follow grant opening")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(canonical, flags)
    except SelfHostError:
        raise
    except (OSError, RuntimeError) as exc:
        raise SelfHostError("Grant file cannot be opened safely") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != caller_uid or before.st_mode & 0o022:
            raise SelfHostError("Grant file must be caller-owned and protected")
        if (
            before.st_dev != before_path.st_dev
            or before.st_ino != before_path.st_ino
            or before.st_size != before_path.st_size
            or before.st_mode != before_path.st_mode
            or before.st_uid != before_path.st_uid
        ):
            raise SelfHostError("Grant file changed between path check and open")
        if before.st_size < 1 or before.st_size > _MAX_GRANT_BYTES:
            raise SelfHostError("Grant file is empty or exceeds the byte limit")
        chunks: list[bytes] = []
        remaining = _MAX_GRANT_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 4_096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        try:
            path_after = canonical.lstat()
        except OSError as exc:
            raise SelfHostError("Grant file path changed while reading") from exc
        identity_before = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mode,
            before.st_uid,
            before.st_gid,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mode,
            after.st_uid,
            after.st_gid,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if (
            identity_before != identity_after
            or path_after.st_dev != before.st_dev
            or path_after.st_ino != before.st_ino
            or path_after.st_size != before.st_size
            or path_after.st_mode != before.st_mode
            or path_after.st_uid != before.st_uid
        ):
            raise SelfHostError("Grant file changed while reading")
        raw = b"".join(chunks)
        if len(raw) != before.st_size or len(raw) > _MAX_GRANT_BYTES:
            raise SelfHostError("Grant file size changed or exceeds the byte limit")
        return raw
    finally:
        os.close(descriptor)


def load_grant(path: str | os.PathLike[str], repo: Any) -> Grant:
    """Read an explicitly supplied, protected grant external to the checkout."""
    root, common, repo_sha = _repository_identity(repo)
    if not isinstance(path, (str, os.PathLike)):
        raise SelfHostError("grant path must be a filesystem path")
    grant_path = Path(path)
    raw = _read_grant(grant_path, root, common)
    payload = _parse_json(raw)
    normalized = _grant_payload(payload)
    if normalized["repo_root"] != str(root) or normalized["git_common_dir"] != str(common):
        raise SelfHostError("Grant repository paths do not match this checkout")
    if normalized["base_revision"] != repo.revision:
        raise SelfHostError("Grant base revision does not match this repository snapshot")
    runtime_root = _runtime_root()
    _outside(runtime_root, _protected(root, common), "Active factory package")
    actual_runner = runner_sha256()
    if normalized["runner_sha256"] != actual_runner:
        raise SelfHostError("Grant runner fingerprint does not match the active package")
    recordable = {
        "schema_version": 1,
        "repo_sha256": repo_sha,
        "grant_sha256": _digest(normalized),
        "base_revision": normalized["base_revision"],
        "issue": normalized["issue"],
        "issue_sha256": normalized["issue_sha256"],
        "paths": normalized["paths"],
        "runner_sha256": normalized["runner_sha256"],
        "recipe_sha256": normalized["recipe_sha256"],
        "image_id": normalized["image_id"],
    }
    validate_record(recordable)
    grant = Grant(
        _repo_root=root,
        _common_dir=common,
        _repo_sha256=repo_sha,
        _grant_sha256=recordable["grant_sha256"],
        base_revision=normalized["base_revision"],
        issue=normalized["issue"],
        issue_sha256=normalized["issue_sha256"],
        paths=tuple(normalized["paths"]),
        runner_sha256=normalized["runner_sha256"],
        recipe_sha256=normalized["recipe_sha256"],
        image_id=normalized["image_id"],
    )
    grant.check(repo, grant.base_revision)
    return grant
