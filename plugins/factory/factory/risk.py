"""Deterministic change-risk assessment for pinned Factory edits.

The assessment consumes the reviewed base graph and a bounded candidate-file
overlay. It never imports or executes repository source. Python dependency
edges are rebuilt, before and after the change, from pinned analysis excerpts,
pinned full text of truncated files and complete changed-file text. Since other
runtime languages are not parsed, every pinned non-document file is
conservatively treated as a possible dependent of a runtime edit.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import ast
from collections import deque
from typing import Any

from . import sources


MAX_CHANGED_PATHS = 12
MAX_AFFECTED_PATHS = 512
MAX_GRAPH_EDGES = 50_000
MAX_OMISSIONS = 32
MAX_OMISSION_PATHS = 12
MAX_INVESTIGATION_READS = 64
MAX_INVESTIGATION_BYTES = 16 * 1024 * 1024
_REVISION_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_BANDS = frozenset({"low", "medium", "high", "unknown"})
_REASONS = frozenset(
    {
        "inert_document_only",
        "business_logic_change",
        "dependency_impact",
        "conservative_runtime_scope",
        "payment_or_refund_signal",
        "authentication_signal",
        "database_signal",
        "verification_control_signal",
        "ci_configuration_signal",
        "agent_instruction_signal",
        "typed_business_rule",
        "graph_coverage_incomplete",
        "analysis_coverage_incomplete",
        "prospective_parse_incomplete",
        "module_resolution_ambiguous",
        "affected_path_limit",
        "analysis_investigation_resolved",
        "relative_import_unresolved",
    }
)
_OMISSION_REASONS = frozenset(
    {
        "analysis_coverage_incomplete",
        "prospective_parse_incomplete",
        "module_resolution_ambiguous",
        "affected_path_limit",
        "relative_import_unresolved",
    }
)
_DOC_SUFFIXES = frozenset({".adoc", ".md", ".markdown", ".rst", ".txt"})
_DOC_TEXT_NAMES = frozenset(
    {"readme.txt", "changelog.txt", "contributing.txt", "license.txt", "notice.txt"}
)
# Every name the dynamic-import check below looks for. A file over a parser
# bound is not parsed, so any of these words in its text counts as a use.
_DYNAMIC_LOADING_WORDS = re.compile(
    r"\b(?:importlib|builtins|__builtins__|import_module|__import__|exec|eval"
    r"|module_from_spec|exec_module|load_module)\b"
)
_STATIC_DATA_SUFFIXES = frozenset(
    {".cfg", ".conf", ".csv", ".ini", ".json", ".lock", ".properties", ".toml", ".tsv", ".txt", ".yaml", ".yml"}
)
_STATIC_METADATA_NAMES = frozenset(
    {".editorconfig", ".gitattributes", ".gitignore", ".gitmodules", ".coveragerc", "authors", "license", "makefile", "notice"}
)
# Bump whenever a rule change can raise the band of an already saved report,
# unless validation can recognize the affected reports by their changed paths.
REPORT_SCHEMA_VERSION = 4
_SENSITIVE_SIGNALS = {
    "payment_or_refund_signal": re.compile(
        r"(?i)(?<![a-z0-9])(?:payments?|refund(?:s|ed|ing|able)?|billing|billable|"
        r"charges?|chargebacks?|payouts?|settlement|ledger|invoices?|subscriptions?|"
        r"credit[ _-]?cards?|paypal)(?![a-z0-9])|"
        # ``stripe`` alone is also a visual pattern, so require an import form.
        r"(?<![a-z0-9])(?:import|from)\s+stripe(?![a-z0-9])|['\"]stripe['\"]|"
        r"支払|決済|返金|請求|課金|精算|台帳|振込|送金|売上|定期購入"
    ),
    "authentication_signal": re.compile(
        r"(?i)(?<![a-z0-9])(?:auth|authenticat(?:e|es|ed|ing|ion|or)|"
        r"(?:un)?authori[sz](?:e|es|ed|er|ing|ation)|credentials?|sessions?|"
        r"tokens?|identity|login|logout|sign[ _-]?in|passwords?|passwd|passphrases?|"
        r"jwt|oauth2?|oidc|saml|csrf|rbac|acls?|is[ _]admin|"
        # ``PermissionError`` handling is ordinary file I/O, not access control.
        r"permissions?(?![ _-]?(?:error|denied))|"
        r"access[ _]control|(?:api|secret|private)[ _-]?keys?|client[ _]secrets?)(?![a-z0-9])|"
        r"認証|認可|資格情報|セッション|トークン|本人確認|ログイン|ログアウト|"
        r"パスワード|暗証番号|アクセス制御|権限"
    ),
    "database_signal": re.compile(
        r"(?i)(?<![a-z0-9])(?:databases?|db|sql|migrations?|migrate[ds]?|schemas?|sqlite|"
        r"postgres(?:ql)?|mysql|mariadb|psycopg[0-9]?|mongo(?:db|ose)?|dynamodb|firestore|"
        r"redis|orm|prisma|knex)(?![a-z0-9])|"
        # SQL statements are data access even when no database word is nearby.
        # Lowercase prose such as "delete from the list" must stay unmatched,
        # so the short forms are case-sensitive and the rest need SQL syntax.
        r"(?<![a-z0-9])(?-i:SELECT\s[^;]{0,300}?\sFROM|INSERT\s+INTO|DELETE\s+FROM)(?![a-z0-9])|"
        r"(?<![a-z0-9])(?:select\s+\*\s+from|(?:create|alter|drop|truncate)\s+table|"
        r"delete\s+from\s+[\w.\"`]{1,128}\s+where|"
        r"update\s+[\w.\"`]{1,128}\s+set)(?![a-z0-9])|"
        r"(?<![a-z0-9])insert\s+into\s+[\w.\"`]{1,128}\s*(?:\(|values(?![a-z0-9]))|"
        r"(?<![a-z0-9])cursor\s*\.\s*execute(?:many|script)?\s*\(|"
        r"データベース|データ保存|DB移行|マイグレーション|スキーマ|永続化|SQL"
    ),
}
# Changed paths that can alter how tests or configured checks are collected,
# selected, or judged. An implementer that edits these can weaken the evidence
# that later verification relies on, so they always require the high-risk path
# (two independent risk reviews and an explicit operator rollback approval).
_VERIFICATION_DIR_NAMES = frozenset(
    {"test", "tests", "__tests__", "testing", "spec", "specs", "e2e", "fixtures", "testdata"}
)
_VERIFICATION_FILE_NAMES = frozenset(
    {
        ".coveragerc",
        ".mocharc.cjs",
        ".mocharc.js",
        ".mocharc.json",
        ".mocharc.yaml",
        ".mocharc.yml",
        ".nycrc",
        "build.gradle",
        "build.gradle.kts",
        "cargo.toml",
        "cmakelists.txt",
        "conftest.py",
        "ctestcustom.cmake",
        "gnumakefile",
        "gradle.properties",
        "justfile",
        "makefile",
        "noxfile.py",
        "package.json",
        "phpunit.xml",
        "phpunit.xml.dist",
        "pom.xml",
        "pyproject.toml",
        "pytest.ini",
        "settings.gradle",
        "settings.gradle.kts",
        "setup.cfg",
        "sitecustomize.py",
        "tox.ini",
        "usercustomize.py",
    }
)
_VERIFICATION_FILE_RE = re.compile(
    r"(?i)(?:"
    # ``test*.py`` is unittest discovery's default pattern (no underscore needed),
    # so it also covers pytest's ``test_*.py``.
    r"test[^/]*\.py|[^/]*_test\.(?:py|go|rb|rs|exs?)|[^/]*_spec\.rb|"
    r"[^/]*\.(?:test|spec)\.(?:[cm]?[jt]sx?)|"
    # Vitest falls back to vite.config.* (its ``test`` property) when no
    # vitest.config.* exists, and vitest.workspace.* selects test projects.
    r"(?:jest|vitest|vite|karma|playwright|cypress|ava|babel)\.conf(?:ig)?(?:\.[a-z]+)*|"
    r"vitest\.(?:workspace|projects)(?:\.[a-z]+)*"
    r")\Z"
)
# Case-sensitive so that names such as ``Contest.java`` are not matched.
_VERIFICATION_CLASS_FILE_RE = re.compile(r"[^/]*(?:Test|Tests)\.(?:java|kt|scala|cs)\Z")
# CI configuration decides which checks run outside Factory, and agent
# instructions decide what later agents do.  Edit validation already refuses the
# best known of them (``AGENTS.md``, ``.github/``); these rules also cover the
# files that it accepts, such as a plugin's own ``skills/<name>/SKILL.md``.
_CI_DIR_NAMES = frozenset(
    {
        ".azure-pipelines", ".buildkite", ".circleci", ".forgejo", ".gitea", ".gitlab",
        ".semaphore", ".teamcity", ".tekton", ".woodpecker",
    }
)
_CI_FILE_RE = re.compile(
    r"(?:\.gitlab-ci(?:[.-][^/]*)?\.ya?ml|\.(?:travis|appveyor|drone|woodpecker|cirrus)\.ya?ml|"
    r"appveyor\.ya?ml|buildkite\.(?:ya?ml|json)|\.cirrus\.star|"
    r"(?:azure|bitbucket)-pipelines(?:[.-][^/]*)?\.ya?ml|cloudbuild(?:[.-][^/]*)?\.(?:ya?ml|json)|"
    r"buildspec(?:[.-][^/]*)?\.ya?ml|jenkinsfile(?:[.-][^/]*)?)\Z"
)
# A closed list of tools: an unlisted one is not detected, as the docs say.
_AGENT_INSTRUCTION_DIR_NAMES = frozenset(
    {
        ".agents", ".amazonq", ".augment", ".claude", ".clinerules", ".codex", ".continue", ".cursor", ".gemini",
        ".junie", ".kiro", ".opencode", ".roo", ".trae", ".windsurf",
    }
)
_AGENT_INSTRUCTION_FILE_RE = re.compile(
    r"(?:(?:agents?|claude|codex|gemini|qwen|warp)(?:\.(?:local|override))?\.md|skill\.md|copilot-instructions\.md|"
    r"\.(?:cursor|windsurf|cline|roo)rules|\.goosehints)\Z"
)
_RECIPE_WORKSPACE_PREFIX = "/workspace/"


def _recipe_token_path(token: str) -> str | None:
    """Return the repository-relative path a recipe argv token names, if any."""
    candidate = token
    if candidate.startswith("-"):
        # Option-embedded paths such as --config=pytest.ini or -c=setup.cfg.
        _option, separator, value = candidate.partition("=")
        if not separator:
            return None
        candidate = value
    # Checks run their argv with /workspace as the working directory, so a
    # relative token is resolved against it.  Execution resolves redundant
    # separators, ``.`` and ``..`` components (``custom//verify.py``,
    # ``custom/../verify.py``, ``/./workspace/verify.py`` and the out-and-back
    # ``../workspace/verify.py``), so normalize the absolute path the same way
    # and keep it only when the result lies inside /workspace.
    if not candidate.startswith("/"):
        candidate = _RECIPE_WORKSPACE_PREFIX + candidate
    components: list[str] = []
    for part in candidate.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            # ``/..`` is ``/`` on POSIX.
            if components:
                components.pop()
            continue
        components.append(part)
    if components[:1] != [_RECIPE_WORKSPACE_PREFIX.strip("/")]:
        return None
    components = components[1:]
    candidate = "/".join(components)
    # A name such as ``./-check.py`` is a file here: options returned above.
    if not candidate or not sources._safe_relative_path(candidate):
        return None
    # Checks run their argv from /workspace, so any token may name a repository
    # file: extensionless scripts (``acceptance``), paths with spaces and long
    # paths included.  Command words such as ``python3`` are kept too; they only
    # matter if the change edits a repository path of that name.
    return unicodedata.normalize("NFC", candidate).casefold()


# ``python -m mod`` (also clustered after no-argument flags, as in ``-Im mod``
# or ``-mmod``) runs a module that the interpreter resolves from /workspace.
_PYTHON_MODULE_OPTION_RE = re.compile(r"-[bBdEiIOPqsSuvx]*m(.*)", re.DOTALL)


def _python_module_paths(module: str) -> list[str]:
    """Return repository files that ``python -m module`` may execute."""
    # The path finder resolves any component to a file name, so hyphenated and
    # non-ASCII names (``custom-ci``) run too.  Components that are empty,
    # ``.``-relative or contain a path separator are not module names; each
    # resulting path is still checked by _recipe_token_path.
    parts = module.split(".")
    if any(not part or "/" in part or "\\" in part or "\0" in part for part in parts):
        return []
    candidates = [
        "/".join(parts) + ".py",
        "/".join(parts) + "/__main__.py",
    ]
    # Importing a dotted module runs every enclosing package's __init__.py.
    candidates.extend("/".join(parts[:index]) + "/__init__.py" for index in range(1, len(parts) + 1))
    return [path for item in candidates if (path := _recipe_token_path("./" + item)) is not None]


def _attached_short_option_paths(token: str) -> list[str]:
    """Return paths a short option may carry attached, as in ``-cpytest.ini``.

    Short options may be clustered (``-qcpytest.ini``), so every suffix that
    follows a run of option letters is a candidate value.  Over-inclusion only
    fails closed: a listed path matters only when a change edits it.
    """
    # An attached value may itself contain ``=`` (``-csettings=ci.ini`` names
    # ``settings=ci.ini``); the ``-c=VALUE`` form is handled by _recipe_token_path.
    if not token.startswith("-") or token.startswith("--"):
        return []
    paths: list[str] = []
    for index in range(2, len(token)):
        if not token[index - 1].isascii() or not token[index - 1].isalpha():
            break
        path = _recipe_token_path(token[index:])
        if path is not None:
            paths.append(path)
    return paths


def recipe_check_paths(recipe: Any) -> list[str]:
    """Return repository-relative paths named in recipe check argv.

    Literal path tokens are kept, and so are the repository files a Python
    ``-m`` module invocation executes.  Over-inclusion only fails closed: a
    listed path matters only when a change edits it.
    """
    found: set[str] = set()
    checks = recipe.get("checks") if isinstance(recipe, dict) else None
    for check in checks if isinstance(checks, list) else []:
        argv = check.get("argv") if isinstance(check, dict) else None
        expect_module = operands = False
        for token in argv if isinstance(argv, list) else []:
            if not isinstance(token, str) or not token:
                expect_module = False
                continue
            if expect_module:
                found.update(_python_module_paths(token))
                expect_module = False
            option = _PYTHON_MODULE_OPTION_RE.fullmatch(token)
            if option is not None:
                if option.group(1):
                    found.update(_python_module_paths(option.group(1)))
                else:
                    expect_module = True
            # After ``--`` a leading dash may belong to a file name or to an
            # option of a forwarded command, so keep both readings.
            for value in {token, "./" + token} if operands and token.startswith("-") else (token,):
                path = _recipe_token_path(value)
                if path is not None:
                    found.add(path)
            operands = operands or token == "--"
            found.update(_attached_short_option_paths(token))
    return sorted(found)


def is_verification_control_path(path: str, recipe_paths: Any = ()) -> bool:
    """Return whether an edited path can change test or check behavior."""
    if not isinstance(path, str) or not path:
        return False
    normalized = unicodedata.normalize("NFC", path)
    folded = normalized.casefold()
    components = folded.split("/")
    if any(component in _VERIFICATION_DIR_NAMES for component in components[:-1]):
        return True
    if components[-1] in _VERIFICATION_FILE_NAMES:
        return True
    basename = normalized.rsplit("/", 1)[-1]
    if _VERIFICATION_FILE_RE.fullmatch(basename) or _VERIFICATION_CLASS_FILE_RE.fullmatch(basename):
        return True
    for recipe_path in recipe_paths or ():
        if isinstance(recipe_path, str) and (
            folded == recipe_path or folded.startswith(recipe_path + "/")
        ):
            return True
    return False


def control_file_signals(path: str) -> set[str]:
    """Return the reasons why this path is CI configuration or an agent instruction."""
    if not isinstance(path, str) or not path:
        return set()
    *directories, name = unicodedata.normalize("NFC", path).casefold().split("/")
    signals = set()
    if (
        _CI_FILE_RE.fullmatch(name)
        or not _CI_DIR_NAMES.isdisjoint(directories)
        or directories[-1:] == ["buildkite"] and re.fullmatch(r"pipeline\.(?:ya?ml|json)", name)
        or any(pair in {(".github", "workflows"), (".github", "actions")} for pair in zip(directories, directories[1:]))
    ):
        signals.add("ci_configuration_signal")
    if _AGENT_INSTRUCTION_FILE_RE.fullmatch(name) or not _AGENT_INSTRUCTION_DIR_NAMES.isdisjoint(directories):
        signals.add("agent_instruction_signal")
    return signals


def _band_may_have_risen(report: dict[str, Any]) -> bool:
    """Tell whether newer rules could raise the band of this saved report.

    Version 2 added sensitive signals. Version 3 reads imports past the excerpt
    limit, parser bounds and mixed-case suffixes, which can widen the affected
    set, raise "medium" to "high", or leave either unresolved. Version 4 reads
    more base-side imports, which can widen the affected set of any change.
    """
    return report.get("schema_version") in (1, 2, 3) and report.get("band") in ("medium", "high")


def judged_by_older_rules(report: Any) -> bool:
    """Recognize a well-formed report whose band the current rules no longer accept."""
    if not isinstance(report, dict) or report.get("band") not in ("low", "medium", "high"):
        return False
    if _band_may_have_risen(report):
        return True
    if report["band"] == "high":
        return False
    changed = report.get("changed_paths")
    return _ordered_paths(changed, MAX_CHANGED_PATHS) and any(control_file_signals(path) for path in changed)


def _always_high_path(path: str, recipe_paths: Any = ()) -> bool:
    return is_verification_control_path(path, recipe_paths) or bool(control_file_signals(path))


_SENSITIVE_PATH_ONLY = re.compile(r"(?i)(?<![a-z0-9])checkout(?:_|-)?(?:flow|session|payment)(?![a-z0-9])")


def _canonical_digest(value: Any) -> str | None:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _valid_path(path: Any) -> bool:
    if not isinstance(path, str) or not sources._safe_relative_path(path):
        return False
    if len(path) > 1_024 or len(path.split("/")) > 32:
        return False
    return not any(
        len(component) > 255 or sources._windows_component_violations(component)
        for component in path.split("/")
    )


def _ordered_paths(value: Any, limit: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= limit
        and all(_valid_path(path) for path in value)
        and value == sorted(set(value))
    )


def _valid_omissions(value: Any) -> bool:
    if not isinstance(value, list) or len(value) > MAX_OMISSIONS:
        return False
    keys = {"reason", "count", "paths", "paths_truncated"}
    previous = ""
    for omission in value:
        if not isinstance(omission, dict) or set(omission) != keys:
            return False
        reason = omission.get("reason")
        count = omission.get("count")
        paths = omission.get("paths")
        truncated = omission.get("paths_truncated")
        if (
            not isinstance(reason, str)
            or reason not in _OMISSION_REASONS
            or reason <= previous
            or type(count) is not int
            or not 1 <= count <= 2_147_483_647
            or not _ordered_paths(paths, MAX_OMISSION_PATHS)
            or type(truncated) is not bool
            or count < len(paths)
            or (not truncated and count != len(paths))
        ):
            return False
        previous = reason
    return True


def _valid_investigation(value: Any, omissions: list[dict[str, Any]]) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "initial_reasons", "final_reasons", "reread_paths"
    }:
        return False
    initial = value.get("initial_reasons")
    final = value.get("final_reasons")
    reread = value.get("reread_paths")
    allowed = _OMISSION_REASONS | {"graph_coverage_incomplete"}
    if (
        not isinstance(initial, list)
        or initial != sorted(set(initial))
        or any(not isinstance(item, str) or item not in allowed for item in initial)
        or not isinstance(final, list)
        or final != sorted(set(final))
        or any(not isinstance(item, str) or item not in _OMISSION_REASONS for item in final)
        or not _ordered_paths(reread, MAX_INVESTIGATION_READS)
        or final != sorted({item["reason"] for item in omissions})
    ):
        return False
    return True


def validate_change_risk(
    report: Any,
    *,
    base_revision: str,
    graph_digest: str,
    edit_digest: str,
    recipe_digest: str,
    changed_paths: list[str] | None = None,
) -> bool:
    """Validate the host-generated report and its pinned input bindings."""
    expected_keys = {
        "schema_version", "band", "reasons", "base_revision", "graph_digest",
        "edit_digest", "recipe_digest", "changed_paths", "affected_paths", "omissions",
        "investigation",
    }
    if not isinstance(report, dict) or set(report) != expected_keys:
        return False
    if (
        type(report.get("schema_version")) is not int
        or report["schema_version"] not in {1, 2, 3, REPORT_SCHEMA_VERSION}
        or not isinstance(report.get("band"), str)
        or report.get("band") not in _BANDS
        or report.get("base_revision") != base_revision
        or not isinstance(base_revision, str)
        or not _REVISION_RE.fullmatch(base_revision)
        or report.get("graph_digest") != graph_digest
        or report.get("edit_digest") != edit_digest
        or report.get("recipe_digest") != recipe_digest
        or not all(
            isinstance(value, str) and _SHA256_RE.fullmatch(value)
            for value in (graph_digest, edit_digest, recipe_digest)
        )
        or not _ordered_paths(report.get("changed_paths"), MAX_CHANGED_PATHS)
        or not _ordered_paths(report.get("affected_paths"), MAX_AFFECTED_PATHS)
        or not _valid_omissions(report.get("omissions"))
        or not _valid_investigation(report.get("investigation"), report.get("omissions"))
    ):
        return False
    reasons = report.get("reasons")
    if (
        not isinstance(reasons, list)
        or not reasons
        or len(reasons) > len(_REASONS)
        or any(not isinstance(reason, str) or reason not in _REASONS for reason in reasons)
        or reasons != sorted(set(reasons))
    ):
        return False
    if changed_paths is not None:
        try:
            expected_paths = sorted(set(changed_paths))
        except (TypeError, ValueError):
            return False
        if not _ordered_paths(expected_paths, MAX_CHANGED_PATHS) or report["changed_paths"] != expected_paths:
            return False
    if bool(report["omissions"]) != (report["band"] == "unknown"):
        return False
    if report["band"] == "low" and reasons != ["inert_document_only"]:
        return False
    # A saved report cannot be reclassified without its sources, so require a
    # fresh assessment where newer rules could raise it. "low" covers inert
    # documents only, which no newer rule reads, and "unknown" already stops.
    if _band_may_have_risen(report):
        return False
    # Reports saved before these edits were classified high by path (or
    # altered since) must not let such edits skip the high-risk approval path.
    if report["band"] in {"low", "medium"} and any(
        _always_high_path(path) for path in report["changed_paths"]
    ):
        return False
    if report["band"] == "unknown" and not any(
        reason in _OMISSION_REASONS for reason in reasons
    ):
        return False
    return True


def change_risk_digest(report: Any) -> str | None:
    """Return the canonical report digest when its host shape is valid."""
    if not isinstance(report, dict):
        return None
    base_revision = report.get("base_revision")
    graph_digest = report.get("graph_digest")
    edit_digest = report.get("edit_digest")
    recipe_digest = report.get("recipe_digest")
    if not validate_change_risk(
        report,
        base_revision=base_revision,
        graph_digest=graph_digest,
        edit_digest=edit_digest,
        recipe_digest=recipe_digest,
        changed_paths=report.get("changed_paths"),
    ):
        return None
    return _canonical_digest(report)


def regression_evidence_matches(
    evidence: Any,
    *,
    candidate_snapshot_digest: str,
    image_id: str,
    recipe_digest: str,
    change_risk_digest: str,
    check_ids: list[str],
    require_pass: bool = True,
) -> bool:
    """Require every selected frozen regression check to pass its exact binding."""
    expected_keys = {
        "schema_version", "candidate_snapshot_digest", "image_id", "recipe_digest",
        "change_risk_digest", "check_ids", "results",
    }
    if not isinstance(evidence, dict) or set(evidence) != expected_keys:
        return False
    if (
        type(evidence.get("schema_version")) is not int
        or evidence["schema_version"] != 1
        or evidence.get("candidate_snapshot_digest") != candidate_snapshot_digest
        or evidence.get("image_id") != image_id
        or evidence.get("recipe_digest") != recipe_digest
        or evidence.get("change_risk_digest") != change_risk_digest
        or not isinstance(check_ids, list)
        or len(check_ids) > 100
        or any(not isinstance(item, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", item) for item in check_ids)
        or len(set(check_ids)) != len(check_ids)
        or evidence.get("check_ids") != check_ids
        or type(require_pass) is not bool
        or not isinstance(candidate_snapshot_digest, str)
        or not _SHA256_RE.fullmatch(candidate_snapshot_digest)
        or not isinstance(image_id, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
        or not isinstance(recipe_digest, str)
        or not _SHA256_RE.fullmatch(recipe_digest)
        or not isinstance(change_risk_digest, str)
        or not _SHA256_RE.fullmatch(change_risk_digest)
    ):
        return False
    results = evidence.get("results")
    if not isinstance(results, list) or len(results) != len(check_ids):
        return False
    for check_id, result in zip(check_ids, results):
        exit_code = result.get("exit_code") if isinstance(result, dict) else None
        timed_out = result.get("timed_out") if isinstance(result, dict) else None
        if (
            not isinstance(result, dict)
            or set(result)
            - {
                "id", "passed", "exit_code", "timed_out", "duration_seconds",
                "stdout_bytes", "stderr_bytes", "stdout_truncated", "stderr_truncated",
                "diagnostic_status", "diagnostic_id",
            }
            or result.get("id") != check_id
            or type(result.get("passed")) is not bool
            or (exit_code is not None and type(exit_code) is not int)
            or type(timed_out) is not bool
            or (exit_code is None and timed_out is False)
            or result["passed"] is not (type(exit_code) is int and exit_code == 0 and timed_out is False)
            or (
                require_pass
                and (
                    result["passed"] is not True
                    or type(exit_code) is not int
                    or exit_code != 0
                    or timed_out is not False
                )
            )
        ):
            return False
        duration = result.get("duration_seconds")
        if duration is not None and (
            isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not 0 <= duration <= 3_600
        ):
            return False
        for field in ("stdout_bytes", "stderr_bytes"):
            count = result.get(field)
            if count is not None and (
                type(count) is not int or not 0 <= count <= 2_147_483_647
            ):
                return False
        for field in ("stdout_truncated", "stderr_truncated"):
            if field in result and type(result[field]) is not bool:
                return False
        if "diagnostic_status" in result or "diagnostic_id" in result:
            pair = (result.get("diagnostic_status"), result.get("diagnostic_id"))
            if pair not in {
                ("reported", "exit_nonzero"),
                ("reported", "timeout"),
                ("reported", "format_mismatch"),
                ("reported", "missing_expected_field"),
                ("suppressed", "diagnostic_suppressed"),
                ("absent", "no_diagnostic"),
            }:
                return False
    return True


def runtime_paths(report: dict[str, Any], recipe_paths: Any = ()) -> list[str]:
    """Return changed paths plus every pinned non-document dependent.

    Files that are always high risk (for example ``fixtures/expected.txt`` or
    ``skills/x/SKILL.md``) stay in the set even when their suffix looks like a document, so the regression
    checks mapped to them are still required after the change is rated high.
    Pass the recipe's check paths so files named only by check argv stay too.
    """
    changed = report.get("changed_paths", [])
    affected = report.get("affected_paths", [])
    return sorted(
        {
            path
            for path in changed
            if not _is_inert_document(path)
            or _always_high_path(path, recipe_paths or ())
        }
        | {
            path
            for path in affected
            if not _is_inert_document(path)
        }
    )


def mapped_regression_check_ids(recipe: dict[str, Any], required_paths: list[str]) -> list[str] | None:
    """Return frozen acceptance check IDs covering each required path."""
    if not isinstance(recipe, dict) or not isinstance(recipe.get("checks"), list):
        return None
    by_path: dict[str, list[str]] = {}
    selected: list[str] = []
    for check in recipe["checks"]:
        if not isinstance(check, dict) or check.get("category") != "acceptance":
            continue
        paths = check.get("regression_paths", [])
        if not isinstance(paths, list) or not paths:
            continue
        check_id = check.get("id")
        if not isinstance(check_id, str):
            return None
        if any(path in required_paths for path in paths):
            selected.append(check_id)
            for path in paths:
                by_path.setdefault(path, []).append(check_id)
    if any(path not in by_path for path in required_paths):
        return None
    return selected or None


def required_regression_check_ids(
    recipe: dict[str, Any], report: dict[str, Any]
) -> list[str] | None:
    """Derive regression IDs from the pinned risk paths and operator recipe."""
    if not isinstance(report, dict) or report.get("band") not in _BANDS:
        return None
    if report["band"] == "unknown":
        return None
    recipe_paths = recipe_check_paths(recipe)
    # A low or medium report that edits a file the pinned recipe's checks name
    # was produced without that recipe context (for example, before such edits
    # were rated high).  Fail closed so it cannot skip the high-risk approvals.
    changed = report.get("changed_paths")
    if report["band"] in {"low", "medium"} and (
        not isinstance(changed, list)
        or any(_always_high_path(path, recipe_paths) for path in changed)
    ):
        return None
    paths = runtime_paths(report, recipe_paths)
    if report["band"] == "low":
        return [] if not paths else None
    if not paths:
        return None
    return mapped_regression_check_ids(recipe, paths)


def assess_change_risk(
    graph: dict[str, Any],
    analysis: dict[str, Any],
    edits: list[dict[str, Any]],
    *,
    repo: sources.Repository | None = None,
    base_revision: str,
    graph_digest: str,
    edit_digest: str,
    recipe_digest: str,
    business_rule_bundle: dict[str, Any] | None = None,
    recipe_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Classify bounded validated edits against the reviewed graph and overlay."""
    normalized_edits = _normalize_edits(edits)
    if (
        not isinstance(graph, dict)
        or graph.get("revision") != base_revision
        or not isinstance(analysis, dict)
        or analysis.get("revision") != base_revision
        or not all(
            isinstance(value, str) and _SHA256_RE.fullmatch(value)
            for value in (graph_digest, edit_digest, recipe_digest)
        )
        or _canonical_digest(graph) != graph_digest
        or _canonical_digest(normalized_edits) != edit_digest
        or len(normalized_edits) > MAX_CHANGED_PATHS
    ):
        raise ValueError("Change risk inputs do not match their pinned identities")

    changed_paths = sorted(item["path"] for item in normalized_edits)
    overlay = {item["path"]: item["content"] for item in normalized_edits}
    omissions: dict[str, set[str]] = {}
    reasons: set[str] = set()
    base_adjacency = _validated_base_adjacency(graph)
    reread_paths: list[str] = []
    pinned_contents: dict[str, str] = {}
    expanded_contents: dict[str, str] = {}
    investigation_bytes = 0
    initial_investigation_reasons: set[str] = set()
    # Unchanged Python files over a parser bound. Their imports are not known,
    # so each one is taken to depend on every changed file.
    size_limited: set[str] = set()
    needs_runtime_investigation = any(not _is_inert_document(path) for path in changed_paths)
    has_unparsed_runtime = _has_unparsed_runtime_sources(graph, analysis, overlay)
    if needs_runtime_investigation:
        graph_summary = graph.get("summary")
        if isinstance(graph_summary, dict):
            omitted_edges = graph_summary.get("omitted_edges")
            if type(omitted_edges) is int and omitted_edges > 0:
                initial_investigation_reasons.add("graph_coverage_incomplete")
            python_omissions = graph_summary.get("python_omissions")
            if isinstance(python_omissions, dict) and type(python_omissions.get("total")) is int and python_omissions["total"] > 0:
                initial_investigation_reasons.add("analysis_coverage_incomplete")
        initial_omissions: dict[str, set[str]] = {}
        _prospective_adjacency(analysis, overlay, initial_omissions)
        initial_investigation_reasons.update(
            reason for reason in initial_omissions if reason in _OMISSION_REASONS
        )
        if initial_omissions:
            initial_investigation_reasons.add("analysis_coverage_incomplete")
        (
            expanded_contents,
            pinned_contents,
            reread_paths,
            investigation_bytes,
        ) = _investigate_pinned_inputs(
            repo,
            base_revision,
            analysis,
            changed_paths,
            overlay,
            omissions,
            include_all_runtime=has_unparsed_runtime,
        )
        _has_analysis_coverage_gap(analysis, omissions, changed_paths)
        candidate_adjacency, candidate_paths = _prospective_adjacency(
            analysis, overlay, omissions, expanded_contents=expanded_contents,
            size_limited=size_limited,
        )
        # The graph can lack base imports, and a deleted or renamed target no
        # longer resolves in the candidate, so read the base side as well.
        for target, dependents in _pinned_base_adjacency(
            analysis, pinned_contents, omissions
        ).items():
            base_adjacency.setdefault(target, set()).update(dependents)
        dynamic_imports = not has_unparsed_runtime and _has_dynamic_imports(
            analysis, overlay, pinned_contents, size_limited
        )
        if dynamic_imports:
            additional_expanded, additional_contents, reread_paths, investigation_bytes = (
                _investigate_pinned_inputs(
                    repo,
                    base_revision,
                    analysis,
                    changed_paths,
                    overlay,
                    omissions,
                    include_all_runtime=True,
                    existing_contents=pinned_contents,
                    already_reread_paths=reread_paths,
                    bytes_already_read=investigation_bytes,
                )
            )
            expanded_contents.update(additional_expanded)
            pinned_contents.update(additional_contents)
            _has_analysis_coverage_gap(analysis, omissions, changed_paths)
        if initial_investigation_reasons and not omissions and not size_limited:
            reasons.add("analysis_investigation_resolved")
        reasons.update(reason for reason in omissions if reason in _REASONS)
    else:
        # Documentation edges are deliberately excluded from executable risk.
        # No source-graph gap can change an inert-document-only classification.
        candidate_adjacency = {}

    affected = _reverse_closure(
        sorted(set(changed_paths) | size_limited), base_adjacency, candidate_adjacency
    )
    if needs_runtime_investigation:
        if size_limited:
            reasons.add("conservative_runtime_scope")
        if has_unparsed_runtime or dynamic_imports:
            affected = sorted(
                set(affected)
                | _conservative_runtime_scope(graph, analysis, overlay, candidate_paths)
            )
            reasons.add("conservative_runtime_scope")
    if len(affected) > MAX_AFFECTED_PATHS:
        full_affected = affected
        affected = full_affected[:MAX_AFFECTED_PATHS]
        _add_omission(
            omissions,
            "affected_path_limit",
            *full_affected[MAX_AFFECTED_PATHS:],
            count=len(full_affected) - MAX_AFFECTED_PATHS,
        )
        reasons.add("affected_path_limit")

    if any(not _is_inert_document(path) for path in changed_paths):
        reasons.add("business_logic_change")
    else:
        reasons.add("inert_document_only")
    if len(affected) > len(changed_paths):
        reasons.add("dependency_impact")
    signals = _sensitive_signals(
        changed_paths, affected, overlay, graph, analysis, pinned_contents
    )
    if any(is_verification_control_path(path, recipe_paths or ()) for path in changed_paths):
        signals.add("verification_control_signal")
    for path in changed_paths:
        signals |= control_file_signals(path)
    reasons.update(signals)
    if business_rule_bundle is not None:
        reasons.add("typed_business_rule")

    if omissions:
        band = "unknown"
        for reason in omissions:
            if reason in _REASONS:
                reasons.add(reason)
    elif signals or business_rule_bundle is not None:
        band = "high"
    elif reasons == {"inert_document_only"}:
        band = "low"
    else:
        band = "medium"

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "band": band,
        "reasons": sorted(reasons),
        "base_revision": base_revision,
        "graph_digest": graph_digest,
        "edit_digest": edit_digest,
        "recipe_digest": recipe_digest,
        "changed_paths": changed_paths,
        "affected_paths": sorted(affected),
        "omissions": _project_omissions(omissions),
        "investigation": {
            "initial_reasons": sorted(initial_investigation_reasons),
            "final_reasons": sorted(key for key in omissions if "#count" not in key),
            "reread_paths": sorted(reread_paths),
        },
    }
    if not validate_change_risk(
        report,
        base_revision=base_revision,
        graph_digest=graph_digest,
        edit_digest=edit_digest,
        recipe_digest=recipe_digest,
        changed_paths=changed_paths,
    ):
        raise ValueError("Deterministic change-risk assessment produced an invalid report")
    return report


def _normalize_edits(edits: Any) -> list[dict[str, Any]]:
    if not isinstance(edits, list) or not edits or len(edits) > MAX_CHANGED_PATHS:
        raise ValueError("Change risk requires a bounded nonempty edit list")
    normalized = []
    seen: set[str] = set()
    total_bytes = 0
    for item in edits:
        if not isinstance(item, dict) or set(item) != {"path", "content"}:
            raise ValueError("Change risk edit has an invalid shape")
        path, content = item.get("path"), item.get("content")
        if not _valid_path(path) or path in seen or (content is not None and not isinstance(content, str)):
            raise ValueError("Change risk edit has an invalid path or content")
        if isinstance(content, str):
            try:
                content_bytes = len(content.encode("utf-8", "strict"))
            except UnicodeEncodeError as exc:
                raise ValueError("Change risk edit content must be valid UTF-8 text") from exc
            total_bytes += content_bytes
            if content_bytes > sources.MAX_BLOB_BYTES or total_bytes > sources.MAX_TOTAL_BYTES:
                raise ValueError("Change risk edit content exceeds the bounded analysis size")
        seen.add(path)
        normalized.append({"path": path, "content": content})
    return normalized


def _has_analysis_coverage_gap(
    analysis: dict[str, Any], omissions: dict[str, set[str]], changed_paths: list[str]
) -> bool:
    summary = analysis.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Pinned analysis summary is invalid")
    omitted = summary.get("omitted_files")
    details = summary.get("omission_details")
    truncated = summary.get("omission_details_truncated", 0)
    if type(omitted) is not int or omitted < 0 or not isinstance(details, list):
        raise ValueError("Pinned analysis omission evidence is invalid")
    if type(truncated) is not int or truncated < 0:
        raise ValueError("Pinned analysis omission detail bound is invalid")
    if omitted != len(details) + truncated:
        raise ValueError("Pinned analysis omission details do not match their count")
    has_gap = False
    unknown_count = 0
    for item in details:
        if not isinstance(item, dict):
            raise ValueError("Pinned analysis omission detail is invalid")
        path = item.get("path")
        if not isinstance(path, str) or not _valid_path(path):
            has_gap = True
            unknown_count += 1
        elif (
            item.get("reason") == sources.MEDIA_ASSET_REASON
            and sources.is_media_path(path)
            and path not in changed_paths
        ):
            # An unchanged media file cannot depend on the edit. One that the
            # edit replaces or deletes was never shown to the model, so it
            # still counts as a gap.
            continue
        elif _is_potential_runtime_source(path):
            has_gap = True
            _add_omission(omissions, "analysis_coverage_incomplete", path)
    if truncated:
        has_gap = True
        unknown_count += truncated
    if unknown_count:
        _add_omission(
            omissions,
            "analysis_coverage_incomplete",
            count=max(unknown_count, 1),
        )
    if omitted == 0 and (details or truncated):
        raise ValueError("Pinned analysis omission details do not match their count")
    return has_gap


def _investigate_pinned_inputs(
    repo: sources.Repository | None,
    base_revision: str,
    analysis: dict[str, Any],
    changed_paths: list[str],
    overlay: dict[str, str | None],
    omissions: dict[str, set[str]],
    *,
    include_all_runtime: bool = False,
    existing_contents: dict[str, str] | None = None,
    already_reread_paths: list[str] | None = None,
    bytes_already_read: int = 0,
) -> tuple[dict[str, str], dict[str, str], list[str], int]:
    entries = analysis.get("files")
    assert isinstance(entries, list)
    by_path = {
        item["path"]: item
        for item in entries
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    changed_existing = [
        by_path[path]
        for path in changed_paths
        if path in by_path and not _is_inert_document(path)
    ]
    changed_existing_paths = {item["path"] for item in changed_existing}
    complete_contents = dict(existing_contents or {})
    complete_contents.update({
        item["path"]: item["excerpt"]
        for item in changed_existing
        if item.get("excerpt_truncated", False) is False and isinstance(item.get("excerpt"), str)
    })
    changed_existing_to_read = [
        item
        for item in changed_existing
        if item.get("excerpt_truncated") is True
    ]
    truncated_python = [
        item
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and sources.is_python_path(item["path"])
        and item.get("excerpt_truncated") is True
        and item["path"] not in overlay
        and item not in changed_existing
    ]
    truncated_runtime = [
        item
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and _is_runtime_path(item["path"])
        and item.get("excerpt_truncated") is True
    ] if include_all_runtime else []
    requested: dict[str, dict[str, Any]] = {}
    for entry in [*changed_existing_to_read, *truncated_python, *truncated_runtime]:
        requested[entry["path"]] = entry
    reread = set(already_reread_paths or [])
    requested_paths = sorted(set(requested) - reread)
    expanded = {
        path: content
        for path, content in complete_contents.items()
        if path in by_path
        and by_path[path].get("excerpt_truncated") is True
        and path not in overlay
    }
    bytes_read = bytes_already_read
    for path in requested_paths:
        entry = requested[path]
        if repo is None:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        if len(reread) >= MAX_INVESTIGATION_READS:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        size = entry.get("size")
        if type(size) is not int or size < 0 or bytes_read + size > MAX_INVESTIGATION_BYTES:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        blob = entry.get("blob")
        try:
            read = sources.read_pinned_blob(
                repo,
                base_revision,
                path,
                expected_blob=blob if isinstance(blob, str) else None,
                max_bytes=sources.MAX_BLOB_BYTES,
            )
        except sources.SourceError:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        content = read.get("content")
        if not isinstance(content, str) or read.get("revision") != base_revision or read.get("path") != path:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        bytes_read += len(content.encode("utf-8", "strict"))
        complete_contents[path] = content
        if entry.get("excerpt_truncated") is True and path not in overlay:
            expanded[path] = content
        reread.add(path)
    return expanded, complete_contents, sorted(reread), bytes_read


def _validated_base_adjacency(graph: dict[str, Any]) -> dict[str, set[str]]:
    nodes, edges = graph.get("nodes"), graph.get("edges")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("Reviewed graph is incomplete")
    path_by_id: dict[str, str] = {}
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not _valid_path(node.get("path")):
            raise ValueError("Reviewed graph contains an invalid node")
        if node["id"] != "file:" + node["path"] or node["id"] in path_by_id:
            raise ValueError("Reviewed graph node identity is invalid")
        path_by_id[node["id"]] = node["path"]
    adjacency: dict[str, set[str]] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError("Reviewed graph contains an invalid edge")
        kind, source_id, target_id = edge.get("kind"), edge.get("source"), edge.get("target")
        if kind not in {"imports", "tests", "documents"} or source_id not in path_by_id or target_id not in path_by_id:
            raise ValueError("Reviewed graph edge endpoint is invalid")
        if kind in {"imports", "tests"}:
            adjacency.setdefault(path_by_id[target_id], set()).add(path_by_id[source_id])
    return adjacency


def _prospective_adjacency(
    analysis: dict[str, Any],
    overlay: dict[str, str | None],
    omissions: dict[str, set[str]],
    *,
    expanded_contents: dict[str, str] | None = None,
    size_limited: set[str] | None = None,
) -> tuple[dict[str, set[str]], set[str]]:
    entries = analysis.get("files")
    if not isinstance(entries, list) or len(entries) > sources.MAX_SOURCE_FILES:
        raise ValueError("Pinned analysis is incomplete")
    files: dict[str, dict[str, Any]] = {}
    for item in entries:
        if not isinstance(item, dict) or not _valid_path(item.get("path")) or item["path"] in files:
            raise ValueError("Pinned analysis contains invalid file metadata")
        files[item["path"]] = item
    for path, content in (expanded_contents or {}).items():
        entry = files.get(path)
        if entry is None or not isinstance(content, str):
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        files[path] = {
            **entry,
            "excerpt": content,
            "excerpt_truncated": False,
            "excerpt_lines": content.count("\n") + (1 if content else 0),
        }
    for path, content in overlay.items():
        if content is None:
            files.pop(path, None)
        else:
            prior = files.get(path, {})
            files[path] = {
                "path": path,
                "excerpt": content,
                "excerpt_truncated": False,
                "excerpt_lines": content.count("\n") + (1 if content else 0),
                "blob": prior.get("blob", "0" * 40),
                "size": len(content.encode("utf-8", "strict")),
            }
    all_paths = set(files)
    module_index = sources._module_index(files)
    mixed_case = _mixed_case_modules(files)
    adjacency: dict[str, set[str]] = {}
    edge_count = 0
    for path, entry in sorted(files.items()):
        if not sources.is_python_path(path):
            continue
        text = entry.get("excerpt")
        truncated = entry.get("excerpt_truncated", False)
        if not isinstance(text, str) or truncated is not False:
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        imports, omission = sources._extract_imports(text, path)
        if (
            omission == "python_import_size_limit"
            and size_limited is not None
            and path not in overlay
        ):
            size_limited.add(path)
            continue
        if omission is not None or imports is None:
            _add_omission(omissions, "prospective_parse_incomplete", path)
            continue
        for fact in imports:
            targets: list[str] = []
            modules: list[str] = []
            if fact.get("kind") == "import":
                module = fact.get("module")
                if isinstance(module, str):
                    modules.append(module)
                target = sources._resolve_module(module, module_index) if isinstance(module, str) else None
                if target is None and isinstance(module, str) and len(module_index.get(module, set())) > 1:
                    _add_omission(omissions, "module_resolution_ambiguous", path)
                if target:
                    targets.append(target)
            elif fact.get("kind") == "from":
                level = fact.get("level", 0)
                base = sources._relative_import_base(path, fact.get("module"), level, files)
                if base:
                    modules.append(base)
                    modules.extend(f"{base}.{name}" for name in fact.get("names", []))
                    target = sources._resolve_module(base, module_index)
                    if target:
                        targets.append(target)
                    elif len(module_index.get(base, set())) > 1:
                        _add_omission(omissions, "module_resolution_ambiguous", path)
                    elif level > 0 and not any(
                        module.startswith(base + ".") for module in module_index
                    ):
                        _add_omission(omissions, "relative_import_unresolved", path)
                    for imported_name in fact.get("names", []):
                        if imported_name == "*":
                            continue
                        child = sources._resolve_module(f"{base}.{imported_name}", module_index)
                        if child and child not in targets:
                            targets.append(child)
                        elif len(module_index.get(f"{base}.{imported_name}", set())) > 1:
                            _add_omission(omissions, "module_resolution_ambiguous", path)
            # Extra links for mixed-case suffixes. They only add dependents.
            for module in modules:
                targets.extend(
                    other for other in sorted(mixed_case.get(module, ()))
                    if other != path and other not in targets
                )
            for target in targets:
                edge_count += 1
                if edge_count > MAX_GRAPH_EDGES:
                    _add_omission(omissions, "analysis_coverage_incomplete", path)
                    break
                adjacency.setdefault(target, set()).add(path)
            if edge_count > MAX_GRAPH_EDGES:
                break
        if edge_count > MAX_GRAPH_EDGES:
            break

    return adjacency, all_paths


def _pinned_base_adjacency(
    analysis: dict[str, Any],
    pinned_contents: dict[str, str],
    omissions: dict[str, set[str]],
) -> dict[str, set[str]]:
    """Read the base imports from the pinned contents, resolving them widely.

    Every directory above an importer may be its import root, every file of a
    name is linked, and so are the parent packages that an import runs. This
    only adds dependents, so it is never used for the candidate side.
    """
    files = {item["path"]: item for item in analysis["files"]}
    python_paths = sorted(path for path in files if sources.is_python_path(path))
    # Import root -> path below it, with a lowercase suffix -> repository paths.
    roots: dict[str, dict[str, list[str]]] = {}
    for path in python_paths:
        stem, dot, suffix = path.rpartition(".")
        parts = (stem + dot + suffix.lower()).split("/")
        for depth in range(len(parts)):
            below = roots.setdefault("".join(part + "/" for part in parts[:depth]), {})
            below.setdefault("/".join(parts[depth:]), []).append(path)
    indexes: dict[str, dict[str, set[str]]] = {}

    def resolve(root: str, name: str) -> set[str]:
        if root not in indexes:
            below = roots.get(root, {})
            indexes[root] = {
                module: {path for item in items for path in below[item]}
                for module, items in sources._module_index(dict.fromkeys(below)).items()
            }
        return indexes[root].get(name, set())

    adjacency: dict[str, set[str]] = {}
    edge_count = 0
    for path in python_paths:
        entry = files[path]
        text = pinned_contents.get(path, entry.get("excerpt"))
        if not isinstance(text, str) or (
            path not in pinned_contents and entry.get("excerpt_truncated", False) is not False
        ):
            _add_omission(omissions, "analysis_coverage_incomplete", path)
            continue
        # A file that cannot be parsed is reported or covered by the caller.
        imports, _omission = sources._extract_imports(text, path)
        directories = path.split("/")[:-1]
        above = ["".join(part + "/" for part in directories[:depth]) for depth in range(len(directories) + 1)]
        names: set[str] = set()
        packages: set[str] = set()  # Linked by path: a root package has no name.
        for fact in imports or ():
            module = fact.get("module")
            if fact.get("kind") == "import":
                names.add(module)
                continue
            members = [name for name in fact.get("names", []) if name != "*"]
            level = fact.get("level", 0)
            if 0 < level <= len(above):
                below = roots.get(above[-level], {})
                packages.update(*(below.get(init, ()) for init in ("__init__.py", "__init__.pyi")))
            base = sources._relative_import_base(path, module, level, files)
            found = [base, *(f"{base}.{name}" for name in members)] if base else []
            names.update(found)
            if level and not any(resolve(root, name) for root in above for name in found):
                # The package of a relative import is unknown: take what it names.
                names.update([module, *(f"{module}.{name}" for name in members)] if module else members)
        for name in list(names):
            # A path has at most 32 components, so longer prefixes match nothing.
            parts = name.split(".")[:33]
            names.update(".".join(parts[:end]) for end in range(1, len(parts)))
        targets = packages.union(*(resolve(root, name) for name in names for root in above))
        for target in sorted(targets):
            if target == path:
                continue
            edge_count += 1
            if edge_count > MAX_GRAPH_EDGES:
                _add_omission(omissions, "analysis_coverage_incomplete", path)
                return adjacency
            adjacency.setdefault(target, set()).add(path)
    return adjacency


def _mixed_case_modules(files: dict[str, Any]) -> dict[str, set[str]]:
    """Map module names to their files where a suffix is not all lowercase.

    The reviewed graph resolves only lowercase suffixes. Every file of such a
    name is linked, so an ambiguous name never drops a dependent.
    """
    lowered: dict[str, list[str]] = {}
    for path in files:
        if sources.is_python_path(path):
            stem, dot, suffix = path.rpartition(".")
            lowered.setdefault(stem + dot + suffix.lower(), []).append(path)
    if all(paths == [name] for name, paths in lowered.items()):
        return {}
    modules: dict[str, set[str]] = {}
    for module, names in sources._module_index(dict.fromkeys(lowered)).items():
        paths = {path for name in names for path in lowered[name]}
        if any(not path.endswith((".py", ".pyi")) for path in paths):
            modules[module] = paths
    return modules


def _reverse_closure(
    changed_paths: list[str], *adjacencies: dict[str, set[str]]
) -> list[str]:
    reverse: dict[str, set[str]] = {}
    for adjacency in adjacencies:
        for target, sources_for_target in adjacency.items():
            reverse.setdefault(target, set()).update(sources_for_target)
    found = set(changed_paths)
    pending = deque(changed_paths)
    while pending:
        target = pending.popleft()
        for source in sorted(reverse.get(target, ())):
            if source not in found:
                found.add(source)
                pending.append(source)
                if len(found) > MAX_AFFECTED_PATHS:
                    return sorted(found)
    return sorted(found)


def _sensitive_signals(
    changed_paths: list[str],
    affected_paths: list[str],
    overlay: dict[str, str | None],
    graph: dict[str, Any],
    analysis: dict[str, Any],
    prior_contents: dict[str, str],
) -> set[str]:
    texts: list[str] = []
    sensitive_paths = [
        path
        for path in set(changed_paths) | set(affected_paths)
        if not _is_inert_document(path)
    ]
    for path, content in overlay.items():
        if isinstance(content, str) and not _is_inert_document(path):
            texts.append(path)
            texts.append(content)
    for path, content in prior_contents.items():
        if path in affected_paths and not _is_inert_document(path):
            texts.extend((path, content))
    affected = set(affected_paths)
    for node in graph.get("nodes", []):
        if (
            isinstance(node, dict)
            and node.get("path") in affected
            and isinstance(node.get("path"), str)
            and not _is_inert_document(node["path"])
        ):
            text = node.get("excerpt")
            if isinstance(text, str):
                texts.extend((node["path"], text))
    for entry in analysis.get("files", []):
        if (
            isinstance(entry, dict)
            and entry.get("path") in affected
            and isinstance(entry.get("path"), str)
            and not _is_inert_document(entry["path"])
        ):
            excerpt = entry.get("excerpt")
            if isinstance(excerpt, str):
                texts.extend((entry["path"], excerpt))
    joined = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", "\n".join(texts))
    signals = {
        reason for reason, pattern in _SENSITIVE_SIGNALS.items() if pattern.search(joined)
    }
    if any(_SENSITIVE_PATH_ONLY.search(path) for path in sensitive_paths):
        signals.add("payment_or_refund_signal")
    return signals


def _is_inert_document(path: str) -> bool:
    basename = path.rsplit("/", 1)[-1].casefold()
    if basename.endswith(".mdx"):
        return False
    if basename.endswith(".txt"):
        return (
            basename in _DOC_TEXT_NAMES
            or not basename.startswith("requirements")
            and basename != "cmakelists.txt"
        )
    return basename.endswith(tuple(_DOC_SUFFIXES - {".txt"}))


def _is_runtime_path(path: str) -> bool:
    """Treat unknown non-document files as runtime paths for check coverage."""
    return not _is_inert_document(path)


def _is_unparsed_runtime_path(path: str) -> bool:
    if not _is_runtime_path(path) or sources.is_python_path(path):
        return False
    basename = path.rsplit("/", 1)[-1].casefold()
    suffix = basename[basename.rfind(".") :] if "." in basename else ""
    return basename not in _STATIC_METADATA_NAMES and suffix not in _STATIC_DATA_SUFFIXES


def _has_unparsed_runtime_sources(
    graph: dict[str, Any],
    analysis: dict[str, Any],
    overlay: dict[str, str | None],
) -> bool:
    paths = set(overlay)
    entries = analysis.get("files")
    nodes = graph.get("nodes")
    if isinstance(entries, list):
        paths.update(
            item["path"]
            for item in entries
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        )
    if isinstance(nodes, list):
        paths.update(
            node["path"]
            for node in nodes
            if isinstance(node, dict) and isinstance(node.get("path"), str)
        )
    if any(_is_unparsed_runtime_path(path) for path in paths):
        return True
    return any(
        content is not None and _is_runtime_path(path) and not sources.is_python_path(path)
        for path, content in overlay.items()
    )


def _has_dynamic_imports(
    analysis: dict[str, Any],
    overlay: dict[str, str | None],
    pinned_contents: dict[str, str],
    size_limited: set[str],
) -> bool:
    entries = analysis.get("files")
    if not isinstance(entries, list):
        return True
    for entry in entries:
        if not isinstance(entry, dict):
            return True
        path = entry.get("path")
        if not isinstance(path, str) or not sources.is_python_path(path):
            continue
        text = pinned_contents.get(path, entry.get("excerpt"))
        if entry.get("excerpt_truncated") is True and path not in pinned_contents:
            return True
        if not isinstance(text, str) or _has_dynamic_import(
            text, path, None if path in overlay else size_limited
        ):
            return True
    for path, text in overlay.items():
        if text is not None and sources.is_python_path(path) and _has_dynamic_import(text, path):
            return True
    return False


def _names_dynamic_loading(text: str) -> bool:
    """Scan unparsed source, comments and strings included, in linear time."""
    if not text.isascii():
        # Python reads identifiers in NFKC form. One character at a time gives
        # the same ASCII letters and avoids quadratic mark reordering.
        text = re.sub(
            r"[^\x00-\x7f]", lambda match: unicodedata.normalize("NFKC", match.group()), text
        )
    return _DYNAMIC_LOADING_WORDS.search(text) is not None


def _has_dynamic_import(
    text: str, path: str, size_limited: set[str] | None = None
) -> bool:
    _tree, nodes, omission = sources.parse_python_ast(text, path)
    if omission == "python_import_size_limit" and size_limited is not None:
        if _names_dynamic_loading(text):
            return True
        # The caller adds this file and its importers to the affected set, so
        # it needs no whole-repository expansion, which could exceed the limits.
        size_limited.add(path)
        return False
    if omission is not None or nodes is None:
        return True
    dynamic_names = {"__import__", "import_module"}
    importlib_aliases: set[str] = set()
    builtins_aliases: set[str] = set()
    dynamic_attributes = {
        "import_module",
        "__import__",
        "module_from_spec",
        "exec_module",
        "load_module",
    }
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib" or alias.name.startswith("importlib."):
                    importlib_aliases.add(alias.asname or alias.name.split(".", 1)[0])
                if alias.name == "builtins":
                    builtins_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "__import__"
            )
    for _ in range(len(nodes)):
        added = False
        for node in nodes:
            if isinstance(node, ast.Assign):
                targets = node.targets
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
                value = node.value
            else:
                continue
            dynamic_value = (
                isinstance(value, ast.Name) and value.id in dynamic_names
            ) or (
                isinstance(value, ast.Attribute) and value.attr in dynamic_attributes
            )
            if dynamic_value:
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in dynamic_names:
                        dynamic_names.add(target.id)
                        added = True
        if not added:
            break
    for node in nodes:
        if isinstance(node, ast.Subscript):
            base = node.value
            if isinstance(base, ast.Name) and (
                base.id in builtins_aliases or base.id == "__builtins__"
            ):
                return True
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name) and function.id in dynamic_names | {"exec", "eval"}:
            return True
        if isinstance(function, ast.Attribute) and function.attr in dynamic_attributes:
            return True
        if isinstance(function, ast.Name) and function.id == "getattr" and node.args:
            base = node.args[0]
            attribute = node.args[1] if len(node.args) >= 2 else None
            if isinstance(base, ast.Name) and base.id in importlib_aliases:
                if not isinstance(attribute, ast.Constant) or not isinstance(attribute.value, str):
                    return True
                if attribute.value in dynamic_attributes:
                    return True
            if isinstance(base, ast.Name) and (
                base.id in builtins_aliases or base.id == "__builtins__"
            ):
                if not isinstance(attribute, ast.Constant) or not isinstance(attribute.value, str):
                    return True
                if attribute.value == "__import__":
                    return True
            if isinstance(base, ast.Name) and base.id in dynamic_names:
                return True
    return False


def _is_potential_runtime_source(path: str) -> bool:
    return _is_runtime_path(path)


def _conservative_runtime_scope(
    graph: dict[str, Any],
    analysis: dict[str, Any],
    overlay: dict[str, str | None],
    candidate_paths: set[str],
) -> set[str]:
    """Return every pinned non-document path that could depend on a runtime edit.

    The Python graph is useful evidence but cannot establish cross-language or
    dynamic-import absence. Keep the exact dependency closure as a subset and
    add all other files seen in either pinned view. Discovery omissions are
    handled separately as unresolved coverage.
    """
    paths = set(candidate_paths) | set(overlay)
    entries = analysis.get("files")
    nodes = graph.get("nodes")
    if isinstance(entries, list):
        paths.update(
            item["path"]
            for item in entries
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        )
    if isinstance(nodes, list):
        paths.update(
            node["path"]
            for node in nodes
            if isinstance(node, dict) and isinstance(node.get("path"), str)
        )
    return {path for path in paths if not _is_inert_document(path)}


def _add_omission(
    omissions: dict[str, set[str]], reason: str, *paths: str, count: int | None = None
) -> None:
    bucket = omissions.setdefault(reason, set())
    for path in paths:
        if _valid_path(path):
            bucket.add(path)
    if count is not None and count > len(bucket):
        omissions.setdefault(reason + "#count", set()).add(str(count))


def _project_omissions(omissions: dict[str, set[str]]) -> list[dict[str, Any]]:
    projected = []
    for reason in sorted(key for key in omissions if "#count" not in key):
        paths = sorted(omissions[reason])
        count_values = omissions.get(reason + "#count", set())
        reported_count = max([len(paths), *(int(value) for value in count_values)])
        projected_paths = paths[:MAX_OMISSION_PATHS]
        projected.append(
            {
                "reason": reason,
                "count": reported_count,
                "paths": projected_paths,
                "paths_truncated": reported_count > len(projected_paths),
            }
        )
    return projected[:MAX_OMISSIONS]
