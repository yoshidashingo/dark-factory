"""Read-only access to committed repository sources and related issue data.

All repository source reads use Git object IDs from a commit tree. The working
tree is never opened, and parsing is static: source files are not imported or
executed. Limits below bound the data exposed to later factory stages.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import subprocess
import tokenize
import unicodedata
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit


DEFAULT_COMMAND_TIMEOUT = 10.0
MAX_SOURCE_FILES = 2_000
MAX_BLOB_BYTES = 1_048_576
MAX_TOTAL_BYTES = 16_777_216
MAX_EXCERPT_CHARS = 4_000
MAX_FIXTURE_BYTES = 1_048_576
MAX_GRAPH_EDGES = 20_000
MAX_QUERY_HITS = 50
MAX_OMISSION_DETAILS = 2_000
# A committed image, font, PDF, audio or video file holds no code that imports
# another file. It is listed under this reason instead of as unread source.
MEDIA_ASSET_REASON = "media_asset"
MAX_MEDIA_BYTES = MAX_TOTAL_BYTES
# Suffix to (offset, bytes) alternatives. Every pair in one alternative must match.
_MEDIA_SIGNATURES: dict[str, tuple[tuple[tuple[int, bytes], ...], ...]] = {
    ".png": (((0, b"\x89PNG\r\n\x1a\n"),),),
    ".jpg": (((0, b"\xff\xd8\xff"),),),
    ".jpeg": (((0, b"\xff\xd8\xff"),),),
    ".gif": (((0, b"GIF87a"),), ((0, b"GIF89a"),)),
    ".webp": (((0, b"RIFF"), (8, b"WEBP")),),
    ".avif": (((4, b"ftypavif"),), ((4, b"ftypavis"),)),
    ".ico": (((0, b"\x00\x00\x01\x00"),),),
    ".bmp": (((0, b"BM"), (6, b"\x00\x00\x00\x00")),),
    ".tif": (((0, b"II*\x00"),), ((0, b"MM\x00*"),)),
    ".tiff": (((0, b"II*\x00"),), ((0, b"MM\x00*"),)),
    ".woff": (((0, b"wOFF"),),),
    ".woff2": (((0, b"wOF2"),),),
    ".ttf": (((0, b"\x00\x01\x00\x00"),), ((0, b"true"),)),
    ".otf": (((0, b"OTTO"),),),
    ".pdf": (((0, b"%PDF-"),),),
    ".mp3": (((0, b"ID3"),), ((0, b"\xff\xfb"),), ((0, b"\xff\xf3"),), ((0, b"\xff\xf2"),)),
    ".mp4": (((4, b"ftyp"),),),
    ".webm": (((0, b"\x1a\x45\xdf\xa3"),),),
    ".ogg": (((0, b"OggS"),),),
    ".wav": (((0, b"RIFF"), (8, b"WAVE")),),
}
MAX_SENSITIVE_FILES_SHOWN = 20
SecretLocation = tuple[int, int, str]  # One-based line and column, fixed category.
GRAPH_FILE_SCHEMA_VERSION = 3
GRAPH_SCHEMA_VERSION = 4
# Emitted only when the analysis carries facts read past the excerpt limit.
GRAPH_FULL_IMPORT_SCHEMA_VERSION = 5
SYMBOL_GRAPH_VERSIONS = (GRAPH_SCHEMA_VERSION, GRAPH_FULL_IMPORT_SCHEMA_VERSION)
PYTHON_PARSER_VERSION = 2
MAX_IMPORT_FACTS_PER_FILE = 256
MAX_IMPORT_FACTS_TOTAL = 20_000
MAX_IMPORT_FACT_BYTES = 2_097_152
# The line and f-string bounds apply to every parse_python_ast call: Python
# 3.12's tokenize is quadratic in the length of a line, and ast.parse on
# 3.11/3.12 is quadratic in the length of an f-string. The total bound applies
# only to analyze's parsing of truncated files.
MAX_IMPORT_LINE_CHARS = 8_192
MAX_IMPORT_FSTRING_CHARS = 65_536
MAX_IMPORT_PARSE_CHARS = 8_388_608
_IMPORT_OMISSIONS = frozenset({
    "python_syntax_error", "python_ast_depth_limit",
    "python_ast_resource_limit", "python_import_limit", "python_import_size_limit",
})
MAX_AST_NODES = 100_000
MAX_AST_DEPTH = 256
MAX_AST_TOKEN_DEPTH = 64
MAX_AST_OPERATOR_CHAIN = 64
MAX_PYTHON_OMISSION_DETAILS = 2_000
MAX_GRAPH_CACHE_BYTES = 4_194_304

_GIT_OBJECT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_GITHUB_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_ISSUE_REF_RE = re.compile(
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)#(?P<number>[0-9]+)\Z"
)
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+|$)")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-+*](?:[ \t]+|$)|[0-9]{1,9}[.)](?:[ \t]+|$))")
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SECRET_WORD_RE = re.compile(r"(?:^|[._-])(credentials?|secrets?)(?:$|[._-])")
# Program code is often named for the login values it handles (token.ts). These
# words alone do not hold such a file back; its content is still checked.
_AUTH_WORD_RE = re.compile(r"(?:^|[._-])(tokens?|password|passwd)(?:$|[._-])")
_AUTH_WORD_SOURCE_EXTENSIONS = frozenset(
    "ts tsx js jsx mjs cjs py pyi go rs java kt swift rb php c h cc cpp hpp cs scala css scss".split()
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?"
    r"PRIVATE "
    r"KEY-----|"
    r"-----BEGIN ENCRYPTED "
    r"PRIVATE "
    r"KEY-----"
)
_RECOGNIZABLE_TOKEN_RES = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)
_QUOTED_CREDENTIAL_RE = re.compile(
    r"(?im)(?:^|[\s,{])(?:[\"']?)(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|credentials?|private[_-]?key|"
    r"password|passwd|secret|token|aws_secret_access_key)"
    r"(?:[\"']?)\s*[:=]\s*([\"'])([^\"'\r\n]{8,})\1"
)
# The stricter check, only for files that _AUTH_WORD_RE no longer holds back by
# name. Each name is taken once and what follows it is matched in place, and every
# repeat is bounded, so that the search time grows only with the size of the file.
_NAME_RE = re.compile(r"[\w$-]+")
_AUTH_NAME_RE = re.compile(r"(?i)token|password|passwd|secret|api[_-]?key")
# A quoted value of 8 or more characters without spaces or "${", of any length.
_AUTH_LITERAL = (
    r"(?:[rRuUbB]{1,2}(?=[\"']))?([\"'`])(?=[^\"'`\s]{8})"
    r"([^\"'`\s$]*(?:\$(?!\{)[^\"'`\s$]*)*)\1"
)
# A run of spaces is taken whole or not at all ("(?!\s)"). Giving part of it back
# would let two runs share it, and the time would grow with the product of both.
_AUTH_ASSIGNED_RE = re.compile(
    # the end of a quoted key or subscript
    r"[\"']?\]?(?:\[[\w\"']{0,64}\])?[?!]?"
    # "=", ":=", "=>", ":", or a type annotation and "="
    r"(?:(?::\s{0,40}[^=\s;\"`(){},][^=\r\n;\"`(){},]{0,80}?"
    r"|[ \t]{1,40}\*?(?:string|\[\]byte)[ \t]{0,40})=(?!=)"
    r"|\s{0,40}(?::=|=>|=(?!=)|:))\s{0,200}(?!\s)"
    # optionally another value first, then "||", "??" or "or", also on the next line
    r"(?:\(?(?:[^;,(){}\r\n]|\([^()\r\n]{0,120}\)){0,120}?"
    r"(?:\r?\n\s{0,80}(?!\s))?(?:\|\||\?\?|(?<![\w$.])or(?![\w$]))\s{0,80}(?!\s))?"
    + _AUTH_LITERAL
)
_AUTH_DEFINED_RE = re.compile(r"[ \t]{1,40}" + _AUTH_LITERAL)
_DEFINE_RE = re.compile(r"#[ \t]{0,8}define[ \t]{1,8}\Z")
# Field names, routes and keys such as "access_token", "/oauth/token" or "current-password".
_LOWERCASE_NAME_RE = re.compile(r"/?[a-z]+(?:[_./-][a-z]+)+/?|/[a-z]+/?|password|passwd")
_PLACEHOLDER_SECRET_RE = re.compile(
    r"^(?:changeme|change[-_ ]?me|example|dummy|placeholder|replace[-_ ]?me|"
    r"todo|your[-_ ]?.*|x+|\*+|<[^>]+>)$",
    re.IGNORECASE,
)
_SENSITIVE_BASENAMES = {
    ".dockerconfigjson",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "authorized_keys",
    "credentials",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "private_key",
    "private.key",
    "secrets",
    "service-account.json",
    "service-account-key.json",
}
_SENSITIVE_SUFFIXES = {
    ".asc",
    ".gpg",
    ".jks",
    ".key",
    ".keystore",
    ".pem",
    ".p12",
    ".pfx",
    ".tfstate",
}
_SAFE_ENV_TEMPLATE_NAMES = {".env.example", ".env.sample", ".env.template"}
_SHORT_NAME_COMPONENT_RE = re.compile(r"(?i)[A-Z0-9_-]{1,6}~[1-9][0-9]*(?:\.[A-Z0-9_-]{1,3})?\Z")
_AGENT_CONTROL_NAMES = {
    "agent.md", "agents.md", "claude.md", "claude.local.md", "codex.md", "gemini.md",
    ".cursorrules", "copilot-instructions.md",
}
_AGENT_CONTROL_DIRS = {
    ".agents", ".claude", ".codex", ".cursor", ".omc", ".vscode", ".idea",
}
_EXECUTABLE_CONTROL_NAMES = {
    ".mcp.json", ".pre-commit-config.yaml", "devcontainer.json", "tasks.json",
}


class SourceError(ValueError):
    """Raised when a source reference is invalid or cannot be read safely."""


class UnsupportedPlatformError(RuntimeError):
    """This operation has no safe implementation on the current platform."""


class InitialCommitRequired(SourceError):
    """Raised only for a valid, empty Git repository with an unborn branch."""

    factory_failure_class = "initial_commit_required"

    def __init__(self) -> None:
        super().__init__("Git repository requires an initial commit")


class NotGitRepository(SourceError):
    """Raised when a requested working directory is not a Git worktree."""

    factory_failure_class = "not_a_git_repository"

    def __init__(self) -> None:
        super().__init__("Repository path is not a Git working tree")


class CorruptGitHead(SourceError):
    """Raised when Git has a HEAD/ref but cannot resolve it to a commit."""

    factory_failure_class = "corrupt_git_head"

    def __init__(self) -> None:
        super().__init__("Git HEAD or its branch reference is invalid")


class UnbornBranchNeedsReview(SourceError):
    """Raised when HEAD is a valid unborn branch but the repository has other refs/history."""

    factory_failure_class = "unborn_branch"

    def __init__(self) -> None:
        super().__init__("Git HEAD names an unborn branch in a repository with other refs or history")


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SourceError("JSON object contains a duplicate key")
        result[key] = value
    return result


_PROVENANCE_CLASSIFICATIONS = {
    "python-import": "INFERRED",
    "python-ast-definition": "EXTRACTED",
    "python-ast-reference": "EXTRACTED",
    "python-static-reference": "INFERRED",
    "markdown-link": "EXTRACTED",
    "markdown-directory-index": "INFERRED",
    "markdown-wiki-path": "EXTRACTED",
    "markdown-wiki-resolution": "INFERRED",
}


def graph_provenance(value: Any) -> dict[str, str] | None:
    """Return a fresh, allowlisted graph provenance pair, if valid."""

    if not isinstance(value, dict):
        return None
    method = value.get("method")
    classification = value.get("classification")
    if not isinstance(method, str) or not isinstance(classification, str):
        return None
    if _PROVENANCE_CLASSIFICATIONS.get(method) != classification:
        return None
    return {"classification": classification, "method": method}


def git_run(
    root: Path | str,
    *args: str,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    check: bool = True,
    input_data: bytes | None = None,
    index_file: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run Git with an argv vector in ``root`` and a bounded timeout.

    ``check=False`` returns non-zero statuses to the caller; all launch and
    timeout failures are normalized to :class:`SourceError`.
    """

    try:
        cwd = Path(root).expanduser().resolve(strict=True)
        environment = os.environ.copy()
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_CONFIG",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_SYSTEM",
        ):
            environment.pop(key, None)
        environment["GIT_NO_LAZY_FETCH"] = "1"
        if index_file is not None:
            environment["GIT_INDEX_FILE"] = str(index_file)
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(cwd), *args],
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        raise SourceError("Git command could not be completed") from exc
    if check and result.returncode != 0:
        command = args[0] if args else "command"
        raise SourceError(f"Git {command} failed")
    return result


def _is_below_damaged_repository(directory: Path) -> bool:
    """Tell whether the nearest repository above fails at its own root too.

    A healthy one means that the directory is outside its worktree for another
    reason, for example because it is Git metadata or a bare repository.
    """
    for parent in directory.parents:
        metadata = parent / ".git"
        try:
            found = metadata.is_file() or metadata.is_symlink() or (
                metadata.is_dir() and not {"HEAD", "objects", "refs"}.isdisjoint(os.listdir(metadata))
            )
        except OSError:
            found = True  # Git cannot read it either
        if found:
            return git_run(parent, "rev-parse", "--show-toplevel", check=False).returncode != 0
    return False


def _is_empty_unborn_repository(root: Path) -> bool:
    """Recognize only an initialized, empty repository whose HEAD names a branch.

    Raises :class:`CorruptGitHead` when Git metadata is present but malformed,
    and :class:`UnbornBranchNeedsReview` when other refs/history exist.
    """

    head_result = git_run(root, "symbolic-ref", "--quiet", "HEAD", check=False)
    if head_result.returncode != 0:
        raise CorruptGitHead()
    try:
        head_ref = head_result.stdout.decode("utf-8", "strict").strip()
    except UnicodeDecodeError:
        raise CorruptGitHead() from None
    if not head_ref.startswith("refs/heads/"):
        raise CorruptGitHead()
    if git_run(root, "check-ref-format", head_ref, check=False).returncode != 0:
        raise CorruptGitHead()

    # A present but broken branch target is damaged, not a request for a first commit.
    target_result = git_run(root, "show-ref", "--verify", "--quiet", head_ref, check=False)
    if target_result.returncode != 1:
        raise CorruptGitHead()
    refs_result = git_run(
        root,
        "for-each-ref",
        "--count=1",
        "--format=%(refname)",
        check=False,
    )
    if refs_result.returncode != 0:
        raise CorruptGitHead()
    if refs_result.stdout.strip():
        raise UnbornBranchNeedsReview()
    revision_list = git_run(
        root,
        "rev-list",
        "--all",
        "--max-count=1",
        check=False,
    )
    if revision_list.returncode != 0:
        raise CorruptGitHead()
    if revision_list.stdout.strip():
        raise UnbornBranchNeedsReview()
    # A branch that had commits leaves its log behind when its reference is lost.
    log = git_run(root, "rev-parse", "--git-path", "logs/HEAD", check=False)
    try:
        # The path is relative to root, where Git ran, unless it is absolute.
        if log.returncode != 0 or (root / os.fsdecode(log.stdout.rstrip(b"\r\n"))).stat().st_size:
            raise UnbornBranchNeedsReview()
    except FileNotFoundError:
        pass
    except OSError:
        raise CorruptGitHead() from None
    # Reflogs may be off or emptied, so look for a commit that lost its reference.
    objects = git_run(
        root, "cat-file", "--batch-all-objects", "--unordered",
        "--batch-check=%(objecttype)", check=False,
    )
    if objects.returncode != 0:
        raise CorruptGitHead()
    if b"commit" in objects.stdout.split():
        raise UnbornBranchNeedsReview()
    return True


class Repository:
    """A repository snapshot handle whose revision is captured at creation.

    ``state_dir`` is a non-created directory in the main worktree, so linked
    worktrees share the same future state location.
    """

    __slots__ = ("root", "common_dir", "git_dir", "main_root", "_main_error", "_current", "_revision", "_sealed")

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Repository snapshots are immutable")
        object.__setattr__(self, name, value)

    def __init__(self, working_dir: Path | str):
        try:
            candidate = Path(working_dir).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SourceError("Repository path does not exist") from exc
        if not candidate.is_dir():
            raise SourceError("Repository path must be a directory")

        root_result = git_run(candidate, "rev-parse", "--show-toplevel", check=False)
        if root_result.returncode != 0:
            git_metadata = candidate / ".git"
            if git_metadata.exists() or git_metadata.is_symlink() or _is_below_damaged_repository(candidate):
                raise CorruptGitHead()
            raise NotGitRepository()
        try:
            root = Path(root_result.stdout.decode("utf-8", "strict").strip()).resolve(strict=True)
        except (UnicodeDecodeError, OSError, RuntimeError) as exc:
            raise SourceError("Git returned an invalid repository root") from exc
        if not root.is_dir():
            raise SourceError("Git repository root is not a directory")

        common_result = git_run(root, "rev-parse", "--git-common-dir")
        git_result = git_run(root, "rev-parse", "--absolute-git-dir")
        try:
            common_raw = common_result.stdout.decode("utf-8", "strict").strip()
            common_path = Path(common_raw)
            if not common_path.is_absolute():
                common_path = root / common_path
            common_dir = common_path.resolve(strict=True)
            git_dir = Path(git_result.stdout.decode("utf-8", "strict").strip()).resolve(strict=True)
        except (UnicodeDecodeError, OSError, RuntimeError) as exc:
            raise SourceError("Git returned an invalid common metadata directory") from exc

        revision_result = git_run(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            "HEAD^{commit}",
            check=False,
        )
        if revision_result.returncode != 0:
            if _is_empty_unborn_repository(root):
                raise InitialCommitRequired()
            raise SourceError("Git rev-parse failed")
        try:
            revision = revision_result.stdout.decode("ascii", "strict").strip()
        except UnicodeDecodeError as exc:
            raise SourceError("Git returned an invalid revision") from exc
        if not _GIT_OBJECT_RE.fullmatch(revision):
            raise SourceError("Git returned an invalid revision")

        from . import storage

        self.root = root
        self.common_dir = common_dir
        self.git_dir = git_dir
        try:
            self.main_root, self._main_error = storage.main_worktree(git_dir, common_dir, root), None
        except storage.StorageError as exc:
            self.main_root, self._main_error = None, exc
        self._current = False
        self._revision = revision
        self._sealed = True

    @property
    def state_dir(self) -> Path:
        """The private folder. An old, unsafe or unexpected layout is refused."""
        from . import storage

        if self.main_root is None:
            raise storage.StorageError(self._main_error.reason_code, str(self._main_error))
        path = storage.private_dir(self.main_root)
        if not self._current:
            storage.require_current(self)
            object.__setattr__(self, "_current", True)
        else:
            storage.check_private(path)
        return path

    @property
    def revision(self) -> str:
        """The immutable HEAD commit hash captured at construction time."""

        return self._revision


CODEKB_DIRECTORY = "codekb/docs"


def is_generated_asset_path(path: str) -> bool:
    """Recognize factory publication paths excluded from source evidence, old places included."""
    return bool(
        re.fullmatch(
            r"(?:codekb|\.dark-factory)/(?:graphs/graph\.json|domain/knowledge\.json|"
            r"issues/issue-[1-9][0-9]*\.json|knowledge/system-[0-9a-f]{64}\.json)", path)
        or re.fullmatch(
            r"(?:codekb/docs|\.dark-factory/codekb)/(?:business-overview|architecture|code-structure|"
            r"api-documentation|component-inventory|technology-stack|dependencies|code-quality-assessment|"
            r"reverse-engineering-timestamp)\.md", path)
    )


def _media_suffix(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name[name.rfind(".") :].casefold() if "." in name else ""


def is_media_path(path: str) -> bool:
    return _media_suffix(path) in _MEDIA_SIGNATURES


def _is_media_blob(path: str, blob: bytes) -> bool:
    """Return whether a committed blob is a binary media file.

    The name and the leading bytes must agree. A NUL byte is required, because
    Python does not run source that holds one, so a script behind a media
    signature stays unread source. A ZIP end record near the end of the file
    means Python could run it as an archive, so that is not media either.
    """
    return (
        any(
            all(blob.startswith(magic, offset) for offset, magic in signature)
            for signature in _MEDIA_SIGNATURES.get(_media_suffix(path), ())
        )
        and b"\0" in blob
        and b"PK\x05\x06" not in blob[-65_557:]
    )


MAX_UNREAD_MEDIA_PATHS = 12


def unread_media(analysis: Any) -> dict[str, Any] | None:
    """Count and name the media files that no model was shown, within bounds."""
    summary = analysis.get("summary") if isinstance(analysis, dict) else None
    omissions = summary.get("omissions") if isinstance(summary, dict) else None
    count = omissions.get(MEDIA_ASSET_REASON) if isinstance(omissions, dict) else None
    if type(count) is not int or count <= 0:
        return None
    details = summary.get("omission_details")
    paths = sorted(
        item["path"]
        for item in (details if isinstance(details, list) else [])
        if isinstance(item, dict)
        and item.get("reason") == MEDIA_ASSET_REASON
        and isinstance(item.get("path"), str)
        and not _contains_obvious_secret(item["path"])
    )[:MAX_UNREAD_MEDIA_PATHS]
    return {"count": count, "paths": paths, "paths_truncated": count > len(paths)}


def analyze(
    repo: Repository, revision: str, *, sensitive_paths: list[tuple[str, str]] | None = None,
    sensitive_locations: dict[str, SecretLocation] | None = None,
) -> dict[str, Any]:
    """Return bounded text excerpts for regular files in a committed tree.

    Git tree entries, blob sizes, and blob objects are used directly. Symlinks,
    submodules, media files, other binary or non-UTF-8 blobs, credential-named paths, files with
    obvious secret patterns, and files beyond the caps are omitted and counted
    in ``summary``. The content checks are narrow best-effort filters, not a
    complete secret scan. ``sensitive_paths`` receives every path omitted for a
    credential name or pattern, even when ``omission_details`` is already full.
    Optional first-match locations are for terminal diagnostics only. Never
    add them to the artifact, which can be persisted or sent to a model.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(revision, str) or not revision or "\x00" in revision:
        raise SourceError("revision must be a non-empty Git revision")
    commit_result = git_run(
        repo.root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    try:
        resolved_revision = commit_result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SourceError("Git returned an invalid revision") from exc
    if not _GIT_OBJECT_RE.fullmatch(resolved_revision):
        raise SourceError("Git returned an invalid revision")

    tree_result = git_run(repo.root, "ls-tree", "-r", "-l", "-z", "--full-tree", resolved_revision)
    files: list[dict[str, Any]] = []
    omissions: dict[str, int] = {}
    omission_details: list[dict[str, Any]] = []
    sensitive = [] if sensitive_paths is None else sensitive_paths
    seen_paths: set[str] = set()
    scanned_bytes = 0
    media_bytes = 0
    included_bytes = 0
    tracked_entries = 0
    truncated_excerpts = 0
    truncated_python: dict[str, str] = {}

    def omit(reason: str, path: str | None, *, raw_path: bytes | None = None, size: int | None = None) -> None:
        _count(omissions, reason)
        if len(omission_details) >= MAX_OMISSION_DETAILS:
            return
        detail: dict[str, Any] = {"reason": reason}
        if path is not None:
            detail["path"] = path
        elif raw_path is not None:
            detail["path_bytes_hex"] = raw_path.hex()
        if size is not None:
            detail["size"] = size
        omission_details.append(detail)

    for record in tree_result.stdout.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_path = record.partition(b"\t")
        if is_generated_asset_path(raw_path.decode("utf-8", "replace")):
            continue
        tracked_entries += 1
        if not separator:
            raise SourceError("Git returned an invalid tree entry")
        try:
            fields = metadata.decode("ascii", "strict").split()
            path = raw_path.decode("utf-8", "strict")
        except UnicodeDecodeError:
            omit("invalid_path_encoding", None, raw_path=raw_path)
            continue
        if len(fields) != 4:
            raise SourceError("Git returned an invalid tree entry")
        mode, kind, object_id, size_text = fields
        if path in seen_paths:
            continue
        seen_paths.add(path)
        if not _safe_relative_path(path):
            omit("invalid_path", path)
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            parsed_size = int(size_text) if size_text.isdecimal() else None
            omit("non_regular_file", path, size=parsed_size)
            continue
        if _is_sensitive_path(path):
            omit("sensitive_name", path)
            sensitive.append((path, "sensitive_name"))
            continue
        if not _GIT_OBJECT_RE.fullmatch(object_id):
            raise SourceError("Git returned an invalid blob identifier")
        try:
            size = int(size_text)
        except ValueError as exc:
            raise SourceError("Git returned an invalid blob size") from exc
        if size < 0:
            raise SourceError("Git returned an invalid blob size")
        blob = None
        if is_media_path(path) and size <= MAX_MEDIA_BYTES - media_bytes:
            # Every read counts, including a file that turns out not to be media.
            media_bytes += size
            blob = git_run(repo.root, "cat-file", "blob", object_id).stdout
            if len(blob) != size:
                raise SourceError("Git blob size did not match its tree entry")
            if _is_media_blob(path, blob):
                omit(MEDIA_ASSET_REASON, path, size=size)
                continue
        if size > MAX_BLOB_BYTES:
            omit("blob_size_limit", path, size=size)
            continue
        if len(files) >= MAX_SOURCE_FILES:
            omit("file_count_limit", path, size=size)
            continue
        if scanned_bytes + size > MAX_TOTAL_BYTES:
            omit("total_size_limit", path, size=size)
            continue

        if blob is None:
            blob = git_run(repo.root, "cat-file", "blob", object_id).stdout
            if len(blob) != size:
                raise SourceError("Git blob size did not match its tree entry")
        scanned_bytes += size
        if b"\0" in blob:
            omit("binary", path, size=size)
            continue
        try:
            text = blob.decode("utf-8", "strict")
        except UnicodeDecodeError:
            omit("non_utf8_text", path, size=size)
            continue
        offsets = _secret_offsets(text, path)
        locate = sensitive_locations is not None and len(sensitive) < MAX_SENSITIVE_FILES_SHOWN
        first = min(offsets, default=None) if locate else next(offsets, None)
        if first is not None:
            if locate:
                offset, category = first
                sensitive_locations[path] = (
                    text.count("\n", 0, offset) + 1, offset - text.rfind("\n", 0, offset), category
                )
            omit("obvious_secret_content", path, size=size)
            sensitive.append((path, "obvious_secret_content"))
            continue
        excerpt = text[:MAX_EXCERPT_CHARS]
        excerpt_truncated = len(text) > MAX_EXCERPT_CHARS
        if excerpt_truncated:
            truncated_excerpts += 1
            if path.endswith((".py", ".pyi")):
                truncated_python[path] = text
        included_bytes += size
        files.append(
            {
                "path": path,
                "blob": object_id,
                "size": size,
                "excerpt": excerpt,
                "excerpt_truncated": excerpt_truncated,
                "excerpt_lines": excerpt.count("\n") + (1 if excerpt else 0),
            }
        )

    _attach_python_imports(files, truncated_python)
    omitted_files = sum(omissions.values())
    return {
        "revision": resolved_revision,
        "files": files,
        "summary": {
            "tracked_entries": tracked_entries,
            "included_files": len(files),
            "omitted_files": omitted_files,
            "omissions": dict(sorted(omissions.items())),
            "omission_details": omission_details,
            "omission_details_truncated": max(0, omitted_files - len(omission_details)),
            "scanned_blob_bytes": scanned_bytes,
            "included_text_bytes": included_bytes,
            "truncated_excerpts": truncated_excerpts,
            "caps": {
                "source_files": MAX_SOURCE_FILES,
                "blob_bytes": MAX_BLOB_BYTES,
                "total_bytes": MAX_TOTAL_BYTES,
                "excerpt_chars": MAX_EXCERPT_CHARS,
            },
        },
    }


def validate_committed_paths(repo: Repository, revision: str) -> dict[str, Any]:
    """Report Windows-incompatible paths and sibling names that collide.

    Collision keys use NFC normalization followed by case folding. The
    function reads only committed tree names and does not rename or stage files.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(revision, str) or not revision or "\x00" in revision:
        raise SourceError("revision must be a non-empty Git revision")
    commit_result = git_run(
        repo.root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    try:
        resolved_revision = commit_result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SourceError("Git returned an invalid revision") from exc
    if not _GIT_OBJECT_RE.fullmatch(resolved_revision):
        raise SourceError("Git returned an invalid revision")

    tree_result = git_run(repo.root, "ls-tree", "-r", "-z", "--full-tree", resolved_revision)
    violations: list[dict[str, Any]] = []
    collision_groups: dict[tuple[str, str], dict[str, str]] = {}
    path_count = 0
    for record in tree_result.stdout.split(b"\0"):
        if not record:
            continue
        _, separator, raw_path = record.partition(b"\t")
        if not separator:
            raise SourceError("Git returned an invalid tree entry")
        # Count the source entries used by analyze, while checking every path
        # (including generated assets) for naming violations and collisions.
        if not is_generated_asset_path(raw_path.decode("utf-8", "replace")):
            path_count += 1
        try:
            path = raw_path.decode("utf-8", "strict")
        except UnicodeDecodeError:
            violations.append({"path_bytes_hex": raw_path.hex(), "reason": "invalid_path_encoding"})
            continue
        components = path.split("/")
        if (
            not path
            or path.startswith("/")
            or "\x00" in path
            or any(component in {"", ".", ".."} for component in path.split("/"))
        ):
            violations.append({"path": path, "reason": "invalid_relative_path"})
            continue
        parent_key = ""
        for component in components:
            for reason in _windows_component_violations(component):
                violations.append({"path": path, "component": component, "reason": reason})
            normalized_component = _windows_collision_key(component)
            siblings = collision_groups.setdefault((parent_key, normalized_component), {})
            siblings[component] = path
            parent_key = f"{parent_key}/{normalized_component}"

    collisions = []
    for (parent_key, normalized_component), siblings in sorted(collision_groups.items()):
        names = sorted(siblings)
        if len(names) > 1:
            paths = sorted({siblings[name] for name in names})
            collisions.append(
                {
                    "paths": paths,
                    "normalized_component": normalized_component,
                    "parent": parent_key,
                    "reason": "case_or_unicode_normalization_collision",
                }
            )
    violations.sort(key=lambda item: (item.get("path", item.get("path_bytes_hex", "")), item["reason"]))
    return {
        "revision": resolved_revision,
        "path_count": path_count,
        "valid": not violations and not collisions,
        "violations": violations,
        "collisions": collisions,
    }


def read_pinned_blob(
    repo: Repository,
    revision: str,
    path: str,
    *,
    expected_blob: str | None = None,
    max_bytes: int = MAX_BLOB_BYTES,
) -> dict[str, Any]:
    """Read one regular UTF-8 blob from an exact committed tree entry."""

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(revision, str) or not _GIT_OBJECT_RE.fullmatch(revision):
        raise SourceError("revision must be a full lowercase Git object ID")
    if not isinstance(path, str) or not _safe_relative_path(path):
        raise SourceError("path must be a safe repository-relative path")
    if any(_windows_component_violations(part) for part in path.split("/")):
        raise SourceError("path is not Windows-compatible")
    if _is_sensitive_path(path):
        raise SourceError("path is classified as sensitive")
    if (
        not isinstance(max_bytes, int) or isinstance(max_bytes, bool)
        or not 0 <= max_bytes <= MAX_BLOB_BYTES
    ):
        raise SourceError("max_bytes is outside the supported bound")
    commit_result = git_run(
        repo.root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
    )
    try:
        resolved = commit_result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SourceError("Git returned an invalid revision") from exc
    if resolved != revision:
        raise SourceError("revision does not identify the exact pinned commit")
    result = git_run(
        repo.root,
        "--literal-pathspecs", "ls-tree", "-r", "-l", "-z", "--full-tree", revision, "--", path,
    )
    records = [record for record in result.stdout.split(b"\0") if record]
    if len(records) != 1:
        raise SourceError("pinned path is missing or ambiguous")
    metadata, separator, raw_path = records[0].partition(b"\t")
    if not separator:
        raise SourceError("Git returned an invalid tree entry")
    try:
        mode, kind, blob, size_text = metadata.decode("ascii", "strict").split()
        actual_path = raw_path.decode("utf-8", "strict")
    except (UnicodeDecodeError, ValueError) as exc:
        raise SourceError("Git returned invalid pinned path metadata") from exc
    if (
        actual_path != path or mode not in {"100644", "100755"} or kind != "blob"
        or not _GIT_OBJECT_RE.fullmatch(blob) or not size_text.isdecimal()
    ):
        raise SourceError("pinned path is not a regular Git blob")
    size = int(size_text)
    if size > max_bytes:
        raise SourceError("pinned blob exceeds the requested byte limit")
    if expected_blob is not None and (not isinstance(expected_blob, str) or blob != expected_blob):
        raise SourceError("pinned blob does not match the requested base identity")
    raw = git_run(repo.root, "cat-file", "blob", blob).stdout
    if len(raw) != size:
        raise SourceError("Git blob size did not match its tree entry")
    if b"\0" in raw:
        raise SourceError("pinned blob is binary")
    try:
        content = raw.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise SourceError("pinned blob is not UTF-8 text") from exc
    if _contains_obvious_secret(content, path):
        raise SourceError("pinned blob content matches a secret pattern")
    return {
        "revision": revision,
        "path": path,
        "blob": blob,
        "size": size,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "content": content,
    }


def _import_targets(
    path: str,
    fact: dict[str, Any],
    module_index: dict[str, set[str]],
    files: dict[str, dict[str, Any]],
) -> list[str]:
    """Return the included files that one import fact resolves to."""

    targets: list[str] = []
    if fact["kind"] == "import":
        target = _resolve_module(fact["module"], module_index)
        if target:
            targets.append(target)
        return targets
    base = _relative_import_base(path, fact["module"], fact["level"], files)
    if base:
        target = _resolve_module(base, module_index)
        if target:
            targets.append(target)
        for imported_name in fact["names"]:
            if imported_name == "*":
                continue
            child = _resolve_module(f"{base}.{imported_name}", module_index)
            if child and child not in targets:
                targets.append(child)
    return targets


def _import_facts_bytes(facts: list[dict[str, Any]]) -> int:
    """Count one file's facts against MAX_IMPORT_FACT_BYTES, on write and on read."""
    return len(json.dumps(
        facts, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8", "strict"))


def _attach_python_imports(files: list[dict[str, Any]], texts: dict[str, str]) -> None:
    """Record resolvable imports of Python files whose excerpt is truncated.

    The excerpt stays as it was. A file over any bound records a reason and no
    facts, so a graph never holds a partial import list for a file.
    """

    by_path = {entry["path"]: entry for entry in files}
    module_index = _module_index(by_path)
    total_facts = total_bytes = total_chars = 0
    for path in sorted(texts):
        text = texts[path]
        # Split as the parser does; str.splitlines() also splits on form feed.
        lines = re.split(r"\r\n|\r|\n", text)
        line_count = len(lines)
        # A file with a long line is never parsed, so it uses none of the total.
        if _has_oversized_line(text) or total_chars + len(text) > MAX_IMPORT_PARSE_CHARS:
            imports, omission = None, "python_import_size_limit"
        else:
            total_chars += len(text)
            imports, omission = _extract_imports(text, path)
        facts: list[dict[str, Any]] = []
        for fact in imports or []:
            targets = _import_targets(path, fact, module_index, by_path)
            if not targets:
                continue
            names = fact["names"]
            # Rebuilt from the syntax tree: the source line can carry a comment
            # or another statement from past the excerpt.
            statement = f"import {fact['module']}"
            if fact["kind"] == "from":
                module = "." * fact["level"] + (fact["module"] or "")
                statement = f"from {module} import {', '.join(names)}"
                base = _relative_import_base(path, fact["module"], fact["level"], by_path)
                names = [
                    name for name in names
                    if name != "*" and _resolve_module(f"{base}.{name}", module_index)
                ]
            item = {**fact, "names": names}
            if not _import_item_valid(item, line_count):
                omission = "python_import_limit"
                break
            item["text"] = statement[:500]
            facts.append(item)
            if len(facts) > MAX_IMPORT_FACTS_PER_FILE:
                omission = "python_import_limit"
                break
        if omission is None:
            size = _import_facts_bytes(facts)
            if (
                total_facts + len(facts) > MAX_IMPORT_FACTS_TOTAL
                or total_bytes + size > MAX_IMPORT_FACT_BYTES
            ):
                omission = "python_import_limit"
            else:
                total_facts += len(facts)
                total_bytes += size
        by_path[path]["python_imports"] = (
            {"line_count": line_count, "facts": facts}
            if omission is None else {"line_count": line_count, "omission": omission}
        )


def _checked_python_imports(entry: dict[str, Any]) -> dict[str, Any]:
    """Validate the full-file import record of one truncated Python entry."""

    record = entry["python_imports"]
    invalid = SourceError("analysis contains invalid Python import evidence")
    if (
        not entry["path"].endswith((".py", ".pyi"))
        or entry.get("excerpt_truncated") is not True
        or not isinstance(record, dict)
        or set(record) not in ({"line_count", "facts"}, {"line_count", "omission"})
    ):
        raise invalid
    line_count = record["line_count"]
    excerpt_lines = entry["excerpt"].count("\n") + 1
    if type(line_count) is not int or not excerpt_lines <= line_count <= entry["size"] + 1:
        raise invalid
    if "omission" in record:
        if not isinstance(record["omission"], str) or record["omission"] not in _IMPORT_OMISSIONS:
            raise invalid
        return record
    facts = record["facts"]
    if not isinstance(facts, list) or len(facts) > MAX_IMPORT_FACTS_PER_FILE:
        raise invalid
    for item in facts:
        if (
            not isinstance(item, dict)
            or set(item) != {"kind", "module", "level", "line", "names", "text"}
            or not _import_item_valid(item, line_count)
            or (item["kind"] == "import" and not isinstance(item["module"], str))
            or not isinstance(item["text"], str)
            or len(item["text"]) > 500
            or "\x00" in item["text"]
        ):
            raise invalid
    return record


def build_file_graph(
    analysis: dict[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any]:
    """Build a small evidence-backed file graph without executing source code.

    ``analysis`` is expected to be an integrity-checked artifact produced by
    :func:`analyze`; its revision, blob IDs, paths, and excerpt bounds are
    checked again here before deriving graph evidence.

    Python imports are read with :mod:`ast`; Markdown links and wiki links are
    resolved against paths included in the analyzed snapshot. Test-file imports
    are labeled ``tests``. Every edge carries the source commit, path, line,
    and a bounded provenance classification. Wiki aliases and anchors resolve
    to whole-file nodes; heading-level targets are not modeled.
    """

    if not isinstance(analysis, dict):
        raise SourceError("analysis must be a mapping")
    revision = analysis.get("revision")
    entries = analysis.get("files")
    if not isinstance(revision, str) or not _GIT_OBJECT_RE.fullmatch(revision):
        raise SourceError("analysis has an invalid revision")
    if not isinstance(entries, list):
        raise SourceError("analysis files must be a list")
    if len(entries) > MAX_SOURCE_FILES:
        raise SourceError("analysis exceeds the source file limit")

    files: dict[str, dict[str, Any]] = {}
    total_size = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise SourceError("analysis contains an invalid file entry")
        path = entry.get("path")
        blob = entry.get("blob")
        size = entry.get("size")
        excerpt = entry.get("excerpt")
        if (
            not isinstance(path, str)
            or not _safe_relative_path(path)
            or not isinstance(blob, str)
            or not _GIT_OBJECT_RE.fullmatch(blob)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or size > MAX_BLOB_BYTES
            or not isinstance(excerpt, str)
            or len(excerpt) > MAX_EXCERPT_CHARS
        ):
            raise SourceError("analysis contains an invalid file entry")
        excerpt_truncated = entry.get("excerpt_truncated", False)
        excerpt_lines = entry.get("excerpt_lines", excerpt.count("\n") + (1 if excerpt else 0))
        expected_lines = excerpt.count("\n") + (1 if excerpt else 0)
        if (
            not isinstance(excerpt_truncated, bool)
            or not isinstance(excerpt_lines, int)
            or isinstance(excerpt_lines, bool)
            or excerpt_lines != expected_lines
        ):
            raise SourceError("analysis contains invalid excerpt evidence")
        if path in files:
            raise SourceError("analysis contains a duplicate path")
        total_size += size
        if total_size > MAX_TOTAL_BYTES:
            raise SourceError("analysis exceeds the total source size limit")
        files[path] = entry

    full_imports: dict[str, dict[str, Any]] = {}
    total_facts = total_fact_bytes = 0
    for path, entry in files.items():
        if "python_imports" not in entry:
            continue
        record = full_imports[path] = _checked_python_imports(entry)
        if "facts" not in record:
            continue
        total_facts += len(record["facts"])
        try:
            total_fact_bytes += _import_facts_bytes(record["facts"])
        except UnicodeEncodeError as exc:
            raise SourceError("analysis contains invalid Python import evidence") from exc
        if total_facts > MAX_IMPORT_FACTS_TOTAL or total_fact_bytes > MAX_IMPORT_FACT_BYTES:
            raise SourceError("analysis exceeds the Python import fact limit")

    cache_root = None
    if cache_dir is not None:
        try:
            cache_root = _prepare_cache_dir(Path(cache_dir).expanduser())
        except (OSError, RuntimeError) as exc:
            raise SourceError("Graph cache directory is unavailable") from exc
    pending_cache: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    python_omission_counts: dict[str, int] = {}
    python_omission_details: list[dict[str, str]] = []

    def omit_python(path: str, reason: str) -> None:
        _count(python_omission_counts, reason)
        if len(python_omission_details) < MAX_PYTHON_OMISSION_DETAILS:
            python_omission_details.append({"path": path, "reason": reason})

    nodes = [
        {
            "id": _file_node_id(path),
            "kind": "file",
            "path": path,
            "revision": revision,
            "blob": entry["blob"],
            "size": entry["size"],
            "excerpt": entry["excerpt"],
        }
        for path, entry in sorted(files.items())
    ]
    node_ids = {node["path"]: node["id"] for node in nodes}
    module_index = _module_index(files)
    markdown_index = _markdown_path_index(files)
    edges: list[dict[str, Any]] = []
    edge_keys: set[tuple[str, str, str, str, int]] = set()
    omitted_edges = 0
    full_import_edges: list[tuple[str, str, str, int, str, str]] = []

    def add_edge(
        kind: str,
        source_path: str,
        target_path: str,
        line: int,
        text: str,
        method: str,
    ) -> None:
        nonlocal omitted_edges
        if (
            source_path not in node_ids
            or target_path not in node_ids
            or line < 1
            or line > (
                full_imports[source_path]["line_count"] if source_path in full_imports
                else files[source_path].get("excerpt_lines", 0)
            )
        ):
            return
        key = (kind, source_path, target_path, source_path, line)
        if key in edge_keys:
            return
        edge_keys.add(key)
        if len(edges) >= MAX_GRAPH_EDGES:
            omitted_edges += 1
            return
        evidence = {
            "revision": revision,
            "path": source_path,
            "line": line,
            "text": text[:500],
            "provenance": {
                "classification": _PROVENANCE_CLASSIFICATIONS[method],
                "method": method,
            },
        }
        edge_id_payload = json.dumps(
            [kind, node_ids[source_path], node_ids[target_path], revision, source_path, line],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        edges.append(
            {
                "id": "edge:" + hashlib.sha256(edge_id_payload).hexdigest()[:24],
                "kind": kind,
                "source": node_ids[source_path],
                "target": node_ids[target_path],
                "revision": revision,
                "evidence": evidence,
            }
        )

    for path, entry in sorted(files.items()):
        text = entry["excerpt"]
        if path.endswith((".py", ".pyi")):
            if path in full_imports:
                record = full_imports[path]
                if "omission" in record:
                    omit_python(path, record["omission"])
                for fact in record.get("facts", ()):
                    for target in _import_targets(path, fact, module_index, files):
                        full_import_edges.append((
                            _python_edge_kind(path), path, target, fact["line"],
                            fact["text"], "python-import",
                        ))
            elif entry.get("excerpt_truncated", False):
                # A truncated excerpt cannot produce imports, but a visible
                # unsafe nesting shape should retain its specific omission
                # reason instead of disappearing behind the byte cap.
                omit_python(
                    path,
                    _python_ast_preflight(text) or "python_excerpt_truncated",
                )
            else:
                source_digest = hashlib.sha256(text.encode("utf-8", "strict")).hexdigest()
                line_count = text.count("\n") + (1 if text else 0)
                imports = (
                    _read_import_cache(cache_root, entry["blob"], source_digest, line_count)
                    if cache_root is not None else None
                )
                if imports is None:
                    imports, omission = _extract_imports(text, path)
                    if omission is not None:
                        omit_python(path, omission)
                    elif cache_root is not None and imports is not None:
                        pending_cache[entry["blob"]] = (source_digest, imports)
                if imports is not None:
                    for fact in imports:
                        for target in _import_targets(path, fact, module_index, files):
                            line = fact["line"]
                            add_edge(
                                _python_edge_kind(path), path, target, line,
                                _line_text(text, line), "python-import",
                            )

        if path.casefold().endswith((".md", ".markdown")):
            scan_text = _markdown_link_text(text, entry.get("excerpt_truncated", False))
            markdown_matches = list(_markdown_matches(scan_text))
            for match in markdown_matches:
                resolution = _resolve_markdown_target(path, match["target"], files)
                if resolution is not None:
                    target, method = resolution
                    line = text.count("\n", 0, match["start"]) + 1
                    add_edge(
                        "documents",
                        path,
                        target,
                        line,
                        _line_text(text, line),
                        method,
                    )
            for match in _wiki_matches(scan_text, markdown_matches):
                resolution = _resolve_wiki_target(path, match["target"], files, markdown_index)
                if resolution is not None:
                    target, method = resolution
                else:
                    continue
                if target != path:
                    line = text.count("\n", 0, match["start"]) + 1
                    add_edge(
                        "documents",
                        path,
                        target,
                        line,
                        _line_text(text, line),
                        method,
                    )

    # Added last so that the edge limit never drops an edge found without them.
    for edge_args in full_import_edges:
        add_edge(*edge_args)
    edges.sort(key=lambda edge: (edge["kind"], edge["source"], edge["target"], edge["evidence"]["line"]))
    if cache_root is not None:
        for blob, (source_digest, imports) in pending_cache.items():
            _write_import_cache(cache_root, blob, source_digest, imports)
    python_omission_total = sum(python_omission_counts.values())
    return {
        "schema_version": GRAPH_FILE_SCHEMA_VERSION,
        "revision": revision,
        "nodes": nodes,
        "edges": edges,
        "summary": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "omitted_edges": omitted_edges,
            "python_omissions": {
                "total": python_omission_total,
                "counts": dict(sorted(python_omission_counts.items())),
                "details": python_omission_details,
                "details_truncated": max(0, python_omission_total - len(python_omission_details)),
            },
        },
    }


def build_graph(
    analysis: dict[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any]:
    """Build the pinned file graph plus its versioned Python symbol subgraph."""

    graph = build_file_graph(analysis, cache_dir=cache_dir)
    # Local import avoids a module cycle: knowledge uses the pinned Git helpers
    # and parser in this module to derive path-independent facts.
    from . import knowledge

    symbol_graph = knowledge.build_symbol_graph(analysis, cache_dir=cache_dir)
    graph["schema_version"] = (
        GRAPH_FULL_IMPORT_SCHEMA_VERSION
        if any("python_imports" in entry for entry in analysis["files"])
        else GRAPH_SCHEMA_VERSION
    )
    graph["symbol_graph"] = symbol_graph
    graph["summary"]["python_symbols"] = {
        "node_count": symbol_graph["summary"]["node_count"],
        "edge_count": symbol_graph["summary"]["edge_count"],
        "definition_count": symbol_graph["summary"]["definition_count"],
        "reference_count": symbol_graph["summary"]["reference_count"],
        "omissions": symbol_graph["omissions"],
    }
    return graph


def query_graph(graph: dict[str, Any], term: str) -> dict[str, Any]:
    """Return matching file nodes and their directly adjacent graph edges."""

    if not isinstance(graph, dict):
        raise SourceError("graph must be a mapping")
    if not isinstance(term, str) or not term.strip():
        raise SourceError("term must be a non-empty string")
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    revision = graph.get("revision")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise SourceError("graph nodes and edges must be lists")
    needle = term.strip().casefold()
    valid_nodes: dict[str, dict[str, Any]] = {}
    for node in nodes:
        if isinstance(node, dict) and isinstance(node.get("id"), str):
            valid_nodes[node["id"]] = node
    valid_edges = [
        edge
        for edge in edges
        if isinstance(edge, dict)
        and isinstance(edge.get("source"), str)
        and isinstance(edge.get("target"), str)
        and edge["source"] in valid_nodes
        and edge["target"] in valid_nodes
    ]
    matching = [
        node
        for node in valid_nodes.values()
        if needle in str(node.get("path", "")).casefold()
        or needle in str(node.get("excerpt", "")).casefold()
    ]
    matching.sort(key=lambda node: str(node.get("path", "")))
    omitted_hits = max(0, len(matching) - MAX_QUERY_HITS)
    hits = []
    for node in matching[:MAX_QUERY_HITS]:
        adjacent = [
            edge
            for edge in valid_edges
            if edge["source"] == node["id"] or edge["target"] == node["id"]
        ]
        hits.append({"node": node, "edges": adjacent})
    result = {
        "revision": revision,
        "term": term,
        "hits": hits,
        "omitted_hits": omitted_hits,
    }
    version = graph.get("schema_version")
    if type(version) is int and version in {1, 2, GRAPH_FILE_SCHEMA_VERSION, *SYMBOL_GRAPH_VERSIONS}:
        result["graph_schema_version"] = version
    return result


def read_issue(repo: Repository, reference: str, fixture: Path | str | None = None) -> dict[str, Any]:
    """Read one GitHub issue, using an offline JSON fixture when provided.

    Local references (``123`` or ``#123``) are bound to the repository's
    ``origin``. Explicit ``owner/repo#123`` and exact HTTPS GitHub issue URLs
    are accepted only when they match that origin. Without an origin, only an
    explicit reference plus a fixture is allowed. Live reads invoke read-only
    ``gh issue view`` with a timeout and the repository pinned by ``--repo``.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(reference, str) or not reference:
        raise SourceError("issue reference must be a non-empty string")
    origin = _github_origin(repo)
    owner, name = _parse_issue_reference(reference, origin)
    expected_url = f"https://github.com/{owner}/{name}/issues/{_issue_number(reference)}"

    if fixture is not None:
        try:
            fixture_path = Path(fixture).expanduser()
            raw = fixture_path.read_bytes()
        except (OSError, RuntimeError) as exc:
            raise SourceError("Issue fixture could not be read") from exc
        if len(raw) > MAX_FIXTURE_BYTES:
            raise SourceError("Issue fixture exceeds the size limit")
        try:
            payload = json.loads(raw.decode("utf-8", "strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceError("Issue fixture must contain valid JSON") from exc
        return _validate_issue_payload(payload, owner, name, expected_url)

    if origin is None:
        raise SourceError("Live issue lookup requires a GitHub origin")
    if origin != (owner.casefold(), name.casefold()):
        raise SourceError("Issue reference is outside this repository")
    issue_number = _issue_number(reference)
    try:
        result = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                str(issue_number),
                "--repo",
                f"github.com/{owner}/{name}",
                "--json",
                "number,title,body,url,state",
            ],
            cwd=repo.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=DEFAULT_COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceError("GitHub issue lookup could not be completed") from exc
    if result.returncode != 0:
        raise SourceError("GitHub issue lookup failed")
    try:
        payload = json.loads(result.stdout.decode("utf-8", "strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError("GitHub returned invalid issue JSON") from exc
    return _validate_issue_payload(payload, owner, name, expected_url)


def _count(counts: dict[str, int], reason: str) -> None:
    counts[reason] = counts.get(reason, 0) + 1


def _contains_obvious_secret(text: str, path: str | None = None) -> bool:
    """Catch a few high-confidence credential forms before making excerpts.

    This bounded, best-effort filter recognizes private-key headers, common
    common token shapes, and quoted credential assignments. It is not exhaustive.
    Pass ``path`` with the content of a file: source named with a token or
    password word gets a stricter assignment check.
    """

    return next(_secret_offsets(text, path), None) is not None


def _secret_offsets(text: str, path: str | None = None) -> Iterator[tuple[int, str]]:
    """Yield at most one start per rule. Never return a match or its text."""
    if match := _PRIVATE_KEY_RE.search(text):
        yield match.start(), "private_key_header"
    for pattern in _RECOGNIZABLE_TOKEN_RES:
        if match := pattern.search(text):
            yield match.start(), "recognizable_token"
    for match in _QUOTED_CREDENTIAL_RE.finditer(text):
        if not _PLACEHOLDER_SECRET_RE.fullmatch(match.group(2).strip()):
            # Skip the optional single delimiter, including a preceding LF.
            start = match.start()
            if text[start].isspace() or text[start] in ",{":
                start += 1
            yield start, "quoted_credential"
            break
    if path is not None and _is_auth_named_source(path):
        if (start := _auth_source_credential(text)) is not None:
            yield start, "quoted_credential"


def _auth_source_credential(text: str) -> int | None:
    """Return where a token or password name first receives a quoted value."""
    for name in _NAME_RE.finditer(text):
        if not _AUTH_NAME_RE.search(name.group()):
            continue
        match = _AUTH_ASSIGNED_RE.match(text, name.end())
        if match is None and _DEFINE_RE.search(text, max(0, name.start() - 24), name.start()):
            match = _AUTH_DEFINED_RE.match(text, name.end())
        if match is None:
            continue
        value = match.group(2)
        # A message in another language or a plain name is not a credential.
        if value.isascii() and not (
            _LOWERCASE_NAME_RE.fullmatch(value) or _PLACEHOLDER_SECRET_RE.fullmatch(value)
        ):
            return name.start()
    return None


def _windows_component_violations(component: str) -> list[str]:
    reasons = []
    if any(char in '<>:"\\|?*' for char in component):
        reasons.append("windows_invalid_character")
    if any(ord(char) < 0x20 for char in component):
        reasons.append("windows_control_character")
    if component.endswith((" ", ".")):
        reasons.append("windows_trailing_space_or_period")
    if _SHORT_NAME_COMPONENT_RE.fullmatch(component):
        reasons.append("windows_short_name_component")
    reserved_base = component.rstrip(" .").split(".", 1)[0].rstrip(" .").casefold()
    reserved = {"con", "prn", "aux", "nul"}
    reserved.update(f"com{digit}" for digit in "123456789¹²³")
    reserved.update(f"lpt{digit}" for digit in "123456789¹²³")
    if reserved_base in reserved:
        reasons.append("windows_reserved_device_name")
    return reasons


def _windows_collision_key(component: str) -> str:
    normalized = unicodedata.normalize("NFC", component)
    return unicodedata.normalize("NFC", normalized.casefold())


def _safe_relative_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    components = path.split("/")
    return all(component not in {"", ".", ".."} for component in components)


def edit_control_path_reason(path: str) -> str | None:
    """Return the stable reason for an edit path that controls agent execution.

    Comparisons are Unicode-normalized and case-insensitive. ``.gitignore`` is
    the sole Git metadata exception retained for ordinary repository changes.
    """

    if not isinstance(path, str) or not _safe_relative_path(path):
        return "invalid_relative_path"
    components = [unicodedata.normalize("NFC", part).casefold() for part in path.split("/")]
    for index, component in enumerate(components):
        if component == ".github":
            return "hosting_control_path"
        if component == ".gitignore" and index == len(components) - 1:
            continue
        if component == ".git" or (component.startswith(".git") and component != ".gitignore"):
            return "git_control_path"
        if component in _AGENT_CONTROL_DIRS or component in _AGENT_CONTROL_NAMES:
            return "agent_control_path"
        if component in _EXECUTABLE_CONTROL_NAMES:
            return "integration_control_path"
    if components[-1] in _EXECUTABLE_CONTROL_NAMES:
        return "integration_control_path"
    return None


def _is_auth_named_source(path: str) -> bool:
    """Tell whether program source is named with a token or password word."""
    basename = path.rsplit("/", 1)[-1].casefold()
    stem, _, extension = basename.rpartition(".")
    return bool(
        stem and extension in _AUTH_WORD_SOURCE_EXTENSIONS and _AUTH_WORD_RE.search(basename)
    )


def _is_sensitive_path(path: str) -> bool:
    components = [part.casefold() for part in path.split("/")]
    basename = components[-1]
    if any(part in {".ssh", ".direnv"} for part in components):
        return True
    if any(part in {"secrets", ".secrets"} for part in components[:-1]):
        return True
    if basename in _SENSITIVE_BASENAMES:
        return True
    if basename in _SAFE_ENV_TEMPLATE_NAMES:
        return False
    if basename == ".env" or basename.startswith(".env."):
        return True
    if basename == ".envrc" or basename.startswith(".envrc."):
        return True
    if basename.endswith(".env"):
        return True
    if any(basename.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
        return True
    if _SECRET_WORD_RE.search(basename):
        return True
    if _AUTH_WORD_RE.search(basename) and not _is_auth_named_source(path):
        return True
    if len(components) >= 2 and components[-2] == ".aws" and basename in {"credentials", "config"}:
        return True
    if len(components) >= 2 and components[-2] == ".docker" and basename == "config.json":
        return True
    return False


def _github_origin(repo: Repository) -> tuple[str, str] | None:
    result = git_run(repo.root, "config", "--get-all", "remote.origin.url", check=False)
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise SourceError("Could not read repository origin")
    try:
        values = [line for line in result.stdout.decode("utf-8", "strict").splitlines() if line]
    except UnicodeDecodeError as exc:
        raise SourceError("Repository origin is not valid text") from exc
    if not values:
        return None
    if len(values) != 1:
        raise SourceError("Repository has multiple origin URLs")
    identity = _github_repo_from_remote(values[0])
    if identity is None:
        return None
    return identity[0].casefold(), identity[1].casefold()


def _github_repo_from_remote(remote: str) -> tuple[str, str] | None:
    if remote.startswith("git@github.com:"):
        path = remote[len("git@github.com:") :]
    elif remote.startswith("ssh://") or remote.startswith("https://"):
        try:
            parsed = urlsplit(remote)
            if (
                parsed.hostname is None
                or parsed.hostname.casefold() != "github.com"
                or parsed.port is not None
                or parsed.query
                or parsed.fragment
                or parsed.username not in {None, "git"}
                or parsed.password is not None
                or (parsed.scheme == "https" and parsed.username is not None)
                or parsed.scheme not in {"https", "ssh"}
            ):
                return None
            path = parsed.path.lstrip("/")
        except ValueError:
            return None
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(_GITHUB_COMPONENT_RE.fullmatch(part) for part in parts):
        return None
    return parts[0], parts[1]


def _parse_issue_reference(reference: str, origin: tuple[str, str] | None) -> tuple[str, str]:
    if re.fullmatch(r"[0-9]+", reference) or (
        reference.startswith("#") and re.fullmatch(r"[0-9]+", reference[1:])
    ):
        if origin is None:
            raise SourceError("Local issue references require a GitHub origin")
        return origin[0], origin[1]

    match = _ISSUE_REF_RE.fullmatch(reference)
    if match:
        owner, name = match.group("owner"), match.group("repo")
        _validate_issue_number(match.group("number"))
        if origin is not None and origin != (owner.casefold(), name.casefold()):
            raise SourceError("Issue reference is outside this repository")
        return owner, name

    try:
        parsed = urlsplit(reference)
        invalid_url = (
            parsed.scheme != "https"
            or parsed.netloc.casefold() != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or "?" in reference
            or "#" in reference
        )
    except ValueError as exc:
        raise SourceError("Issue URL is invalid") from exc
    if invalid_url:
        raise SourceError("Issue URL must be an exact HTTPS github.com issue URL")
    url_match = re.fullmatch(
        r"/(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)/issues/(?P<number>[0-9]+)",
        parsed.path,
    )
    if not url_match:
        raise SourceError("Issue URL must identify one GitHub issue")
    owner, name = url_match.group("owner"), url_match.group("repo")
    _validate_issue_number(url_match.group("number"))
    if origin is not None and origin != (owner.casefold(), name.casefold()):
        raise SourceError("Issue URL is outside this repository")
    return owner, name


def _issue_number(reference: str) -> int:
    if re.fullmatch(r"[0-9]+", reference):
        return _validate_issue_number(reference)
    if reference.startswith("#") and re.fullmatch(r"[0-9]+", reference[1:]):
        return _validate_issue_number(reference[1:])
    match = _ISSUE_REF_RE.fullmatch(reference)
    if match:
        return _validate_issue_number(match.group("number"))
    try:
        parsed = urlsplit(reference)
    except ValueError as exc:
        raise SourceError("Issue reference is invalid") from exc
    url_match = re.fullmatch(r"/[^/]+/[^/]+/issues/([0-9]+)", parsed.path)
    if not url_match:
        raise SourceError("Issue reference is invalid")
    return _validate_issue_number(url_match.group(1))


def _validate_issue_number(value: str) -> int:
    try:
        number = int(value, 10)
    except (TypeError, ValueError) as exc:
        raise SourceError("Issue number is invalid") from exc
    if number < 1 or number > 2_147_483_647:
        raise SourceError("Issue number is outside the accepted range")
    return number


def _validate_issue_payload(
    payload: Any,
    owner: str,
    name: str,
    expected_url: str,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SourceError("Issue response must be a JSON object")
    number = payload.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number != _issue_number_from_url(expected_url):
        raise SourceError("Issue response number does not match the requested issue")
    title = payload.get("title")
    body = payload.get("body")
    state = payload.get("state")
    url = payload.get("url")
    if not isinstance(title, str) or not title.strip():
        raise SourceError("Issue response has no valid title")
    if body is not None and not isinstance(body, str):
        raise SourceError("Issue response has an invalid body")
    if not isinstance(state, str) or state.upper() not in {"OPEN", "CLOSED"}:
        raise SourceError("Issue response has an invalid state")
    response_identity = _parse_issue_reference(url, None) if isinstance(url, str) else None
    response_number = _issue_number(url) if isinstance(url, str) else None
    if response_identity != (owner, name) and response_identity != (owner.casefold(), name.casefold()):
        raise SourceError("Issue response URL is outside the requested repository")
    if response_number != number:
        raise SourceError("Issue response URL does not match the requested issue")
    repository = payload.get("repository")
    if isinstance(repository, str) and repository.casefold() != f"{owner}/{name}".casefold():
        raise SourceError("Issue fixture repository does not match the requested repository")
    if isinstance(repository, dict):
        full_name = repository.get("full_name")
        if isinstance(full_name, str) and full_name.casefold() != f"{owner}/{name}".casefold():
            raise SourceError("Issue fixture repository does not match the requested repository")
    return {
        "number": number,
        "title": title,
        "body": body,
        "url": expected_url,
        "state": state.upper(),
        "repository": f"{owner}/{name}",
    }


def _issue_number_from_url(url: str) -> int:
    parsed = urlsplit(url)
    match = re.fullmatch(r"/[^/]+/[^/]+/issues/([0-9]+)", parsed.path)
    if not match:
        raise SourceError("Expected issue URL is invalid")
    return _validate_issue_number(match.group(1))


def _file_node_id(path: str) -> str:
    return "file:" + path


def is_python_path(path: str) -> bool:
    """Tell whether a path is Python source, with its suffix in any letter case.

    Checks that skip or clear a file use this. Graph construction stays with
    lowercase suffixes, so that reviewed graphs rebuild unchanged.
    """
    return path.casefold().endswith((".py", ".pyi"))


def _module_index(files: dict[str, dict[str, Any]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for path in files:
        if not path.endswith((".py", ".pyi")):
            continue
        parts = path.rsplit("/", 1)
        filename = parts[-1]
        components = (parts[0].split("/") if len(parts) == 2 else [])
        if filename in {"__init__.py", "__init__.pyi"}:
            module_parts = components
        else:
            module_parts = components + [filename.rsplit(".", 1)[0]]
        if not module_parts:
            continue
        variants = {".".join(module_parts)}
        if module_parts[0] == "src" and len(module_parts) > 1:
            variants.add(".".join(module_parts[1:]))
        for module in variants:
            result.setdefault(module, set()).add(path)
    return result


def _bounded_ast_nodes(root: ast.AST):
    """Yield AST nodes without recursive traversal or an unbounded queue."""

    pending: list[tuple[ast.AST, int]] = [(root, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if visited > MAX_AST_NODES or depth > MAX_AST_DEPTH:
            raise OverflowError("python_ast_resource_limit")
        yield node
        children = list(ast.iter_child_nodes(node))
        if len(pending) + len(children) > MAX_AST_NODES:
            raise OverflowError("python_ast_resource_limit")
        pending.extend((child, depth + 1) for child in reversed(children))


def _has_oversized_line(text: str) -> bool:
    return max(map(len, re.split(r"\r\n|\r|\n", text))) > MAX_IMPORT_LINE_CHARS


def _python_ast_preflight(text: str, *, max_fstring_chars: int | None = None) -> str | None:
    """Reject syntax shapes known to exceed supported parser stack limits.

    ``max_fstring_chars`` also rejects a longer f-string literal. It is one
    STRING token before Python 3.12 and a start/end token pair from 3.12.
    With it set, source that cannot be tokenized is rejected too, so that
    ``ast.parse`` never sees an unchecked f-string.
    """

    nesting = 0
    operator_run = 0
    # Split lines as the parser does; str.splitlines() also splits on form
    # feed, U+0085, U+2028 and others, which breaks tokenizing valid source.
    pieces = io.StringIO(text, newline=None).readlines()
    offsets = [0]
    for piece in pieces:
        offsets.append(offsets[-1] + len(piece))
    fstring_starts: list[int] = []
    try:
        tokens = tokenize.generate_tokens(iter(pieces).__next__)
        for token in tokens:
            if max_fstring_chars is not None:
                # Before 3.12 an unmatched quote does not raise, and the
                # tokens after it can hide an f-string.
                if token.type == tokenize.ERRORTOKEN and token.string in {'"', "'"}:
                    return "python_syntax_error"
                name = tokenize.tok_name[token.type]
                length = 0
                # Only the prefix before the opening quote makes an f-string.
                if name == "STRING" and "f" in re.match("[^\"']*", token.string).group().lower():
                    length = len(token.string)
                elif name in {"FSTRING_START", "TSTRING_START"}:
                    fstring_starts.append(offsets[token.start[0] - 1] + token.start[1])
                elif name in {"FSTRING_END", "TSTRING_END"} and fstring_starts:
                    length = offsets[token.end[0] - 1] + token.end[1] - fstring_starts.pop()
                if length > max_fstring_chars:
                    return "python_import_size_limit"
            if token.type == tokenize.OP and token.string in "([{":
                nesting += 1
                if nesting > MAX_AST_TOKEN_DEPTH:
                    return "python_ast_depth_limit"
            elif token.type == tokenize.OP and token.string in ")]}":
                nesting = max(0, nesting - 1)
            if (token.type == tokenize.OP and token.string in {"+", "-", "~"}) or (
                token.type == tokenize.NAME and token.string == "not"
            ):
                operator_run += 1
                if operator_run > MAX_AST_OPERATOR_CHAIN:
                    return "python_ast_depth_limit"
            else:
                operator_run = 0
    except (tokenize.TokenError, SyntaxError, StopIteration, SystemError, ValueError):
        # CPython 3.13 can raise SystemError or ValueError on malformed source.
        return None if max_fstring_chars is None else "python_syntax_error"
    return None


def _cache_key(blob: str) -> str:
    return hashlib.sha256(f"python-ast:{PYTHON_PARSER_VERSION}:{blob}".encode("ascii")).hexdigest()


def _cache_canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8", "strict")


def _import_item_valid(item: dict[str, Any], line_count: int) -> bool:
    kind, module, level, line, names = (
        item.get("kind"), item.get("module"), item.get("level"), item.get("line"), item.get("names")
    )
    return not (
        not isinstance(kind, str) or kind not in {"import", "from"}
        or (module is not None and (not isinstance(module, str) or len(module) > 500 or "\x00" in module))
        or type(level) is not int or not 0 <= level <= 64
        or type(line) is not int or not 1 <= line <= line_count
        or not isinstance(names, list) or len(names) > 256
        or any(not isinstance(name, str) or len(name) > 500 or "\x00" in name for name in names)
    )


def _cache_imports_valid(value: Any, blob: str, source_digest: str, line_count: int) -> list[dict[str, Any]] | None:
    if not isinstance(value, dict) or set(value) != {
        "schema_version", "parser_version", "blob", "source_sha256", "imports", "sha256"
    }:
        return None
    if (
        type(value.get("schema_version")) is not int or value["schema_version"] != 1
        or type(value.get("parser_version")) is not int or value["parser_version"] != PYTHON_PARSER_VERSION
        or value.get("blob") != blob or value.get("source_sha256") != source_digest
    ):
        return None
    imports = value.get("imports")
    if not isinstance(imports, list) or len(imports) > MAX_AST_NODES:
        return None
    normalized: list[dict[str, Any]] = []
    for item in imports:
        if not isinstance(item, dict) or set(item) != {"kind", "module", "level", "line", "names"}:
            return None
        if not _import_item_valid(item, line_count):
            return None
        normalized.append({**item, "names": list(item["names"])})
    expected = hashlib.sha256(_cache_canonical({
        key: value[key] for key in ("schema_version", "parser_version", "blob", "source_sha256", "imports")
    })).hexdigest()
    if value.get("sha256") != expected:
        return None
    return normalized


def _read_import_cache(cache_dir: Path, blob: str, source_digest: str, line_count: int) -> list[dict[str, Any]] | None:
    path = cache_dir / f"{_cache_key(blob)}.json"
    try:
        before = path.lstat()
        if (
            not path.is_absolute() or not path.parent.samefile(cache_dir)
            or not stat.S_ISREG(before.st_mode) or before.st_mode & 0o077
            or (hasattr(os, "getuid") and before.st_uid != os.getuid())
            or before.st_size > MAX_GRAPH_CACHE_BYTES
        ):
            return None
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
                return None
            chunks: list[bytes] = []
            remaining = MAX_GRAPH_CACHE_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, min(65_536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            after = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                return None
        finally:
            os.close(descriptor)
        raw = b"".join(chunks)
        if len(raw) > MAX_GRAPH_CACHE_BYTES:
            return None
        payload = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_object_without_duplicates)
        return _cache_imports_valid(payload, blob, source_digest, line_count)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, SourceError, ValueError, TypeError):
        return None


def parse_python_ast(
    text: str, path: str
) -> tuple[ast.Module | None, list[ast.AST] | None, str | None]:
    """Parse bounded Python source and return the checked iterative node list."""

    if not isinstance(text, str) or not isinstance(path, str):
        return None, None, "python_invalid_input"
    if _has_oversized_line(text):
        return None, None, "python_import_size_limit"
    preflight = _python_ast_preflight(text, max_fstring_chars=MAX_IMPORT_FSTRING_CHARS)
    if preflight:
        return None, None, preflight
    try:
        tree = ast.parse(text, filename=path)
        nodes = list(_bounded_ast_nodes(tree))
    except (SyntaxError, SystemError, ValueError, TypeError):
        return None, None, "python_syntax_error"
    except (RecursionError, MemoryError):
        return None, None, "python_ast_resource_limit"
    except OverflowError:
        return None, None, "python_ast_resource_limit"
    return tree, nodes, None


def _extract_imports(text: str, path: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    _tree, nodes, omission = parse_python_ast(text, path)
    if omission is not None or nodes is None:
        return None, omission or "python_ast_resource_limit"
    imports: list[dict[str, Any]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            imports.extend(
                {"kind": "import", "module": alias.name, "level": 0, "line": node.lineno, "names": [alias.name]}
                for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            imports.append({
                "kind": "from", "module": node.module, "level": node.level,
                "line": node.lineno, "names": [alias.name for alias in node.names],
            })
    return imports, None


def _prepare_cache_dir(path: Path) -> Path:
    if not path.is_absolute():
        raise SourceError("Graph cache directory must be absolute")
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = current.lstat()
        except OSError as exc:
            raise SourceError("Graph cache directory is unavailable") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise SourceError("Graph cache path contains a non-directory or symlink")
    cache_dir = current.resolve(strict=True)
    cache_info = cache_dir.stat()
    if (
        (hasattr(os, "getuid") and cache_info.st_uid != os.getuid())
        or cache_info.st_mode & 0o077
    ):
        raise SourceError("Graph cache directory must be caller-owned and private")
    return cache_dir


def _write_import_cache(cache_dir: Path, blob: str, source_digest: str, imports: list[dict[str, Any]]) -> None:
    value = {
        "schema_version": 1,
        "parser_version": PYTHON_PARSER_VERSION,
        "blob": blob,
        "source_sha256": source_digest,
        "imports": imports,
    }
    value["sha256"] = hashlib.sha256(_cache_canonical(value)).hexdigest()
    encoded = _cache_canonical(value)
    if len(encoded) > MAX_GRAPH_CACHE_BYTES:
        return
    destination = cache_dir / f"{_cache_key(blob)}.json"
    temporary = cache_dir / f".{os.urandom(16).hex()}.tmp"
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except OSError:
        temporary.unlink(missing_ok=True)


def _resolve_module(module: str, index: dict[str, set[str]]) -> str | None:
    candidates = index.get(module)
    if candidates and len(candidates) == 1:
        return next(iter(candidates))
    return None


def _relative_import_base(
    path: str,
    module: str | None,
    level: int,
    files: dict[str, dict[str, Any]],
) -> str | None:
    if level == 0:
        return module
    parts = path.split("/")
    filename = parts[-1]
    package_parts = parts[:-1]
    if filename in {"__init__.py", "__init__.pyi"}:
        package_parts = parts[:-1]
    if package_parts and package_parts[0] == "src":
        package_parts = package_parts[1:]
    trim = level - 1
    if trim > len(package_parts):
        return None
    if trim:
        package_parts = package_parts[:-trim]
    base_parts = package_parts
    if module:
        base_parts = base_parts + module.split(".")
    return ".".join(base_parts) or None


def _python_edge_kind(path: str) -> str:
    lower = path.casefold()
    basename = lower.rsplit("/", 1)[-1]
    if "/tests/" in f"/{lower}/" or basename.startswith("test_") or basename.endswith("_test.py"):
        return "tests"
    return "imports"


def _resolve_markdown_target(
    source_path: str,
    target_text: str,
    files: dict[str, Any],
) -> tuple[str, str] | None:
    target = target_text.strip().split(maxsplit=1)[0].strip("<>") if target_text.strip() else ""
    if not target:
        return None
    try:
        parsed = urlsplit(target)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    decoded_path = unquote(parsed.path)
    if decoded_path.startswith("/"):
        candidate = posixpath.normpath(decoded_path.lstrip("/"))
    else:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), decoded_path))
    if not _safe_relative_path(candidate):
        return None
    if candidate in files:
        return candidate, "markdown-link"
    if parsed.path.endswith("/"):
        options = [f"{candidate}/README.md", f"{candidate}/readme.md", f"{candidate}/index.md"]
        matches = [option for option in options if option in files]
        return (matches[0], "markdown-directory-index") if matches else None
    return None


def _markdown_path_index(files: dict[str, Any]) -> dict[str, set[str]]:
    """Index included Markdown paths by case-sensitive filename and stem."""

    result: dict[str, set[str]] = {}
    for path in files:
        if not path.casefold().endswith((".md", ".markdown")):
            continue
        filename = path.rsplit("/", 1)[-1]
        stem = filename.rsplit(".", 1)[0]
        result.setdefault(filename, set()).add(path)
        result.setdefault(stem, set()).add(path)
    return result


def _resolve_wiki_target(
    source_path: str,
    target_text: str,
    files: dict[str, Any],
    markdown_index: dict[str, set[str]],
) -> tuple[str, str] | None:
    """Resolve conservative wiki paths without guessing among collisions."""

    target = target_text.strip()
    if not target or target.startswith("/") or "\\" in target:
        return None
    try:
        parsed_target = urlsplit(target)
    except ValueError:
        return None
    if parsed_target.scheme or parsed_target.netloc or parsed_target.query:
        return None
    path = target.split("#", 1)[0].strip()
    if not path:
        return None
    if path.casefold().endswith((".md", ".markdown")):
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path))
        if _safe_relative_path(candidate) and candidate in files and candidate.casefold().endswith((".md", ".markdown")):
            return candidate, "markdown-wiki-path"
        if "/" not in path:
            matches = markdown_index.get(path, set())
            if len(matches) == 1:
                return next(iter(matches)), "markdown-wiki-resolution"
        return None
    if "/" in path:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path))
        if not _safe_relative_path(candidate):
            return None
        matches = [
            f"{candidate}{suffix}"
            for suffix in (".md", ".markdown")
            if f"{candidate}{suffix}" in files
        ]
        if len(matches) == 1:
            return matches[0], "markdown-wiki-resolution"
        return None
    matches = markdown_index.get(path, set())
    if len(matches) == 1:
        return next(iter(matches)), "markdown-wiki-resolution"
    return None


def _markdown_link_text(text: str, excerpt_truncated: bool) -> str:
    """Mask comments, code spans, and code blocks in source order."""

    chars = list(text)

    def mask(start: int, end: int) -> None:
        for index in range(start, end):
            if chars[index] not in "\r\n":
                chars[index] = " "

    runs = list(re.finditer(r"`+", text))
    runs_by_length: dict[int, list[int]] = {}
    run_by_start = {}
    for run_index, run in enumerate(runs):
        runs_by_length.setdefault(len(run.group(0)), []).append(run_index)
        run_by_start[run.start()] = run_index
    run_starts = [run.start() for run in runs]

    # Matched code spans stay within a paragraph and stop before block-code
    # lines. This keeps an unmatched tick from swallowing later paragraphs.
    paragraph_end_by_line: dict[int, int] = {}
    paragraph_lines: list[int] = []
    previous_quote_level: int | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        end = offset + len(line)
        body = line.rstrip("\r\n")
        quoted_body, quote_level = _strip_blockquote_prefix(body)
        fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", quoted_body)
        is_fence = fence_match is not None and (
            fence_match.group(1)[0] != "`" or "`" not in fence_match.group(2)
        )
        is_blank = not quoted_body.strip()
        is_heading = _ATX_HEADING_RE.match(quoted_body) is not None
        is_list_item = _LIST_ITEM_RE.match(quoted_body) is not None
        is_thematic_break = _THEMATIC_BREAK_RE.match(quoted_body) is not None
        quote_transition = previous_quote_level is not None and quote_level != previous_quote_level
        is_block = (
            is_blank
            or is_fence
            or quoted_body.startswith(("    ", "\t"))
            or is_heading
            or is_list_item
            or is_thematic_break
            or quote_transition
        )
        if is_block:
            for line_start in paragraph_lines:
                paragraph_end_by_line[line_start] = offset
            paragraph_lines.clear()
        if not (is_blank or is_fence or quoted_body.startswith(("    ", "\t")) or is_heading or is_thematic_break):
            paragraph_lines.append(offset)
        previous_quote_level = None if is_blank else quote_level
        offset = end
    for line_start in paragraph_lines:
        paragraph_end_by_line[line_start] = len(text)

    fence_character: str | None = None
    fence_length = 0
    fence_quote_level = 0
    cursor = 0
    current_line_start = 0
    current_line_end = text.find("\n") + 1
    if current_line_end == 0:
        current_line_end = len(text)
    current_content_end = current_line_end
    while current_content_end > current_line_start and text[current_content_end - 1] in "\r\n":
        current_content_end -= 1
    while cursor < len(text):
        while cursor >= current_line_end and current_line_end < len(text):
            current_line_start = current_line_end
            next_newline = text.find("\n", current_line_start)
            current_line_end = len(text) if next_newline < 0 else next_newline + 1
            current_content_end = current_line_end
            while current_content_end > current_line_start and text[current_content_end - 1] in "\r\n":
                current_content_end -= 1
        line_start = cursor == current_line_start
        line_end = current_line_end
        content_end = current_content_end

        if line_start:
            body = text[cursor:content_end]
            quoted_body, quote_level = _strip_blockquote_prefix(body)
            fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", quoted_body)
            if fence_character is not None:
                if fence_quote_level and not body.strip():
                    mask(cursor, line_end)
                    cursor = line_end
                    continue
                if quote_level < fence_quote_level:
                    fence_character = None
                    fence_length = 0
                    fence_quote_level = 0
                else:
                    mask(cursor, line_end)
                    if fence_match is not None:
                        marker, rest = fence_match.group(1), fence_match.group(2)
                        if marker[0] == fence_character and len(marker) >= fence_length and not rest.strip():
                            fence_character = None
                            fence_length = 0
                            fence_quote_level = 0
                    cursor = line_end
                    continue

            if fence_match is not None:
                marker, rest = fence_match.group(1), fence_match.group(2)
                if marker[0] != "`" or "`" not in rest:
                    fence_character = marker[0]
                    fence_length = len(marker)
                    fence_quote_level = quote_level
                    mask(cursor, line_end)
                    cursor = line_end
                    continue
            if quoted_body.startswith(("    ", "\t")):
                mask(cursor, line_end)
                cursor = line_end
                continue

        if text.startswith("<!--", cursor):
            close = text.find("-->", cursor + 4)
            end = len(text) if close < 0 else close + 3
            mask(cursor, end)
            cursor = end
            continue

        run_index = run_by_start.get(cursor)
        if run_index is not None:
            run = runs[run_index]
            run_end = run.end()
            backslash_count = 0
            before = cursor - 1
            while before >= 0 and text[before] == "\\":
                backslash_count += 1
                before -= 1
            if backslash_count % 2 == 1:
                cursor = run_end
                continue
            paragraph_start = text.rfind("\n", 0, cursor) + 1
            paragraph_end = paragraph_end_by_line.get(paragraph_start, line_end)
            candidates = runs_by_length[len(run.group(0))]
            first_candidate = bisect.bisect_right(candidates, run_index)
            closing_index = candidates[first_candidate] if first_candidate < len(candidates) else None
            if closing_index is not None and runs[closing_index].start() >= paragraph_end:
                closing_index = None
            if closing_index is not None:
                close_end = runs[closing_index].end()
                mask(cursor, close_end)
                cursor = close_end
            else:
                cursor = run_end
            continue

        cursor += 1

    if excerpt_truncated and chars and not text.endswith(("\n", "\r")):
        final_line = text.rfind("\n") + 1
        mask(final_line, len(chars))
    return "".join(chars)


def _is_markdown_reference_definition(text: str, position: int) -> bool:
    line_start = text.rfind("\n", 0, position) + 1
    line_end = text.find("\n", position)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end]
    return re.match(r"^ {0,3}\[[^\]\r\n]+\]:", line) is not None


def _inside_markdown_link_label(
    text: str,
    position: int,
    end: int,
    link_close_positions: list[int],
) -> bool:
    prefix = text[: max(0, position - 1)]
    opening = prefix.rfind("[")
    closing = prefix.rfind("]")
    if opening <= closing:
        return False
    return bisect.bisect_left(link_close_positions, end) < len(link_close_positions)


def _strip_blockquote_prefix(line: str) -> tuple[str, int]:
    remaining = line
    levels = 0
    while True:
        match = re.match(r"^ {0,3}> ?", remaining)
        if match is None:
            return remaining, levels
        remaining = remaining[match.end() :]
        levels += 1


def _markdown_matches(text: str) -> list[dict[str, Any]]:
    matches = []
    for match in _MARKDOWN_LINK_RE.finditer(text):
        opening = match.start()
        target_start = match.start(1)
        label = text[opening + 1 : target_start - 2]
        if "[" in label or _is_markdown_reference_definition(text, opening):
            continue
        matches.append({"start": opening, "end": match.end(), "target": match.group(1)})
    return matches


def _wiki_matches(text: str, markdown_matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches = []
    cursor = 0
    markdown_index = 0
    link_close_positions = [match.start() for match in re.finditer(r"\]\(", text)]
    while True:
        start = text.find("[[", cursor)
        if start < 0:
            break
        end = text.find("]]", start + 2)
        if end < 0:
            break
        nested_start = text.find("[[", start + 2, end)
        content = text[start + 2 : end]
        if nested_start >= 0 or "[" in content or "]" in content or "\n" in content or "\r" in content:
            cursor = end + 2
            continue
        slash_count = 0
        before = start - 1
        while before >= 0 and text[before] == "\\":
            slash_count += 1
            before -= 1
        if (
            (start > 0 and text[start - 1] == "!")
            or slash_count % 2 == 1
            or _is_markdown_reference_definition(text, start)
            or _inside_markdown_link_label(text, start, end + 2, link_close_positions)
        ):
            cursor = end + 2
            continue
        while markdown_index < len(markdown_matches) and markdown_matches[markdown_index]["end"] <= start:
            markdown_index += 1
        if (
            markdown_index < len(markdown_matches)
            and markdown_matches[markdown_index]["start"] <= start < markdown_matches[markdown_index]["end"]
        ):
            cursor = end + 2
            continue
        target = content.split("|", 1)[0].strip()
        if target:
            matches.append({"start": start, "end": end + 2, "target": target})
        cursor = end + 2
    return matches


def _line_text(text: str, line: int) -> str:
    lines = text.splitlines()
    if line < 1 or line > len(lines):
        return ""
    return lines[line - 1].strip()
