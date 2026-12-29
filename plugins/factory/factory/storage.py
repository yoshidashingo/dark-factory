"""Where Factory keeps files inside a target repository, and how old layouts move there.

Committed artifacts live below ``codekb/`` of the worktree. Private records live
only in ``codekb/state/.git`` of the main worktree: Git never checks out, merges or
restores a path that contains ``.git``, so no commit can plant them, and the
``*`` ignore file next to it keeps ``git clean -fd`` and ``git stash -u`` away.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import sources

ROOT_NAME = "codekb"
LEGACY_NAME = ".dark-factory"
LEGACY_PRIVATE = "dark-factory"
MARKER = "layout-1"
IGNORE = b"*\n"
# ``.docs-new`` and ``.docs-previous`` belong to a CodeKB save that is running or was killed.
_ALLOWED = frozenset({"docs", ".docs-new", ".docs-previous", "graphs", "issues", "knowledge", "domain",
                      "state", "drafts", ".DS_Store"})
_PRIVATE_FOLDERS = ("state", "drafts")
_LEGACY_FOLDERS = ("codekb", "graphs", "issues", "knowledge", "domain", ".codekb-new", ".codekb-previous")
_DOCUMENTS = ("business-overview", "architecture", "code-structure", "api-documentation", "component-inventory",
              "technology-stack", "dependencies", "code-quality-assessment", "reverse-engineering-timestamp")
_DRAFT_RE = re.compile(r"[0-9a-f]{32}\.json\Z")
_PUBLICATIONS = "dark-factory-publications"
_OPEN_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class StorageError(sources.SourceError):
    """A storage layout that Factory refuses. The message holds no repository content."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


def _migration_required() -> StorageError:
    return StorageError(
        "storage_migration_required",
        "This repository still has files of the old storage layout, or a migration that did not finish. "
        "Run factory storage migrate --repo <path> once. Nothing was changed",
    )


def _unsafe() -> StorageError:
    return StorageError(
        "private_storage_unsafe",
        "codekb, codekb/state, codekb/drafts and codekb/state/.git must be real folders of the current user, "
        "and the private ones must not be open to others",
    )


def find(error: BaseException | None) -> StorageError | None:
    """Return the storage refusal that caused an error, if one did."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, StorageError):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


# --- places ------------------------------------------------------------------


def private_dir(main_root: Path) -> Path:
    return main_root / ROOT_NAME / "state" / ".git"


def legacy_path(relative: str) -> str | None:
    """Return the path that an artifact below ``codekb/`` had before."""
    head, _, rest = relative.partition("/")
    if head != ROOT_NAME or not rest:
        return None
    folder, _, name = rest.partition("/")
    return f"{LEGACY_NAME}/{'codekb' if folder == 'docs' else folder}/{name}"


def new_path(legacy: str) -> str | None:
    """Return the place of an old committed artifact, or None for a file that Factory does not know."""
    match = re.fullmatch(
        r"\.dark-factory/(?:(graphs/graph\.json)|(domain/knowledge\.json)|(issues/issue-[1-9][0-9]*\.json)|"
        r"(knowledge/system-[0-9a-f]{64}\.json)|codekb/((?:" + "|".join(_DOCUMENTS) + r")\.md))", legacy)
    if match is None:
        return None
    rest = legacy.split("/", 1)[1]
    return f"{ROOT_NAME}/docs/{match[5]}" if match[5] else f"{ROOT_NAME}/{rest}"


def main_worktree(git_dir: Path, common_dir: Path, root: Path) -> Path:
    """Return the main worktree, which holds the private records of every worktree."""
    if git_dir == common_dir:
        return root
    config = str(common_dir / "config")

    def value(*arguments: str) -> str:
        result = sources.git_run(root, "config", "--file", config, *arguments, check=False)
        return os.fsdecode(result.stdout).rstrip("\n") if result.returncode == 0 else ""

    unknown = StorageError(
        "main_worktree_unknown",
        "Factory keeps private records in the main worktree, and this repository has none that can be "
        "identified (for example a bare repository, or a separate Git directory without core.worktree)",
    )
    if value("--bool", "--get", "core.bare") == "true":
        raise unknown
    configured = value("--get", "core.worktree")
    if configured:
        candidate = common_dir / configured  # an absolute value replaces common_dir
    elif common_dir.name == ".git":
        candidate = common_dir.parent
    else:
        raise unknown
    try:
        candidate = candidate.resolve(strict=True)
        found = sources.git_run(candidate, "rev-parse", "--absolute-git-dir")
        if Path(os.fsdecode(found.stdout).rstrip("\n")).resolve(strict=True) != common_dir:
            raise unknown
    except (OSError, RuntimeError, sources.SourceError):
        raise unknown from None
    return candidate


def other_main_worktree(repo_root: Path | str) -> Path | None:
    """Return the main worktree when ``repo_root`` is a linked worktree of it, for outside-the-repository checks."""
    try:
        repo = sources.Repository(repo_root)
    except (sources.SourceError, OSError, ValueError):
        return None
    return None if repo.main_root in (None, repo.root) else repo.main_root


def worktree_name(repo: sources.Repository) -> str:
    """Name the draft folder of a worktree. Only the main worktree gets ``_main``."""
    if repo.git_dir == repo.common_dir:
        return "_main"
    name = repo.git_dir.name
    return f"_{name}" if name.startswith("_") else name


# --- checks ------------------------------------------------------------------


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(path)


def _folder(path: Path, *, private: bool = False) -> bool:
    """Return False when nothing is there, and refuse anything that is not a safe folder."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise _unsafe() from None
    if _is_link(path) or not stat.S_ISDIR(info.st_mode):
        raise _unsafe()
    if private and os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise _unsafe()
    return True


def _check_tree(root: Path) -> None:
    """Refuse other content in ``codekb/``, and private folders that Git tracks."""
    try:
        if any(name != ROOT_NAME and name.casefold() == ROOT_NAME for name in os.listdir(root)):
            raise StorageError("storage_unexpected_content", "A folder that differs from codekb only in case exists")
        if not _folder(root / ROOT_NAME):
            names: list[str] = []
        else:
            names = os.listdir(root / ROOT_NAME)
    except OSError:
        raise _unsafe() from None
    if set(names) - _ALLOWED:
        raise StorageError(
            "storage_unexpected_content",
            "codekb/ holds content that Factory did not make. Move it elsewhere; Factory does not overwrite it",
        )
    for name in _PRIVATE_FOLDERS:
        _folder(root / ROOT_NAME / name)
    tracked = sources.git_run(root, "ls-files", "-z", "--", *(
        f":(top,icase){ROOT_NAME}/{name}" for name in _PRIVATE_FOLDERS)).stdout
    if tracked:
        raise StorageError(
            "private_storage_tracked",
            "Git tracks files in codekb/state or codekb/drafts. Such records cannot be trusted. "
            "Remove them from Git before you continue",
        )


def _legacy_files(root: Path) -> list[str]:
    """Return the old committed artifacts of the working tree."""
    base = root / LEGACY_NAME
    if _is_link(base):
        return [LEGACY_NAME]
    found: list[str] = []
    for folder in _LEGACY_FOLDERS:
        top = base / folder
        if _is_link(top) or top.is_file():
            found.append(f"{LEGACY_NAME}/{folder}")
            continue
        for directory, folders, files in os.walk(top):
            links = [name for name in folders if _is_link(Path(directory, name))]
            found += [Path(directory, name).relative_to(root).as_posix()
                      for name in (*links, *files) if name != ".DS_Store"]
    return sorted(found)


def _legacy_index(root: Path) -> list[tuple[str, str, str]]:
    """Return (mode, blob, path) of the old committed artifacts in the index."""
    raw = sources.git_run(root, "ls-files", "--stage", "-z", "--", *(
        f":(top){LEGACY_NAME}/{folder}" for folder in _LEGACY_FOLDERS)).stdout
    entries = []
    for record in filter(None, raw.split(b"\0")):
        metadata, _, path = record.partition(b"\t")
        mode, oid, stage = metadata.decode("ascii").split()
        if stage != "0":
            raise _conflict("Old artifacts have unmerged index entries", path.decode("utf-8", "replace"))
        entries.append((mode, oid, path.decode("utf-8", "surrogateescape")))
    return entries


def require_current(repo: sources.Repository) -> None:
    """Refuse an old, unfinished or unexpected layout. Changes nothing."""
    _check_tree(repo.root)
    if repo.main_root not in (None, repo.root):
        _check_tree(repo.main_root)
    if os.path.lexists(repo.common_dir / LEGACY_PRIVATE) or _legacy_files(repo.root) or _legacy_index(repo.root):
        raise _migration_required()
    if repo.main_root is not None:
        check_private(private_dir(repo.main_root))


def require_current_at(root: Path | str) -> None:
    require_current(sources.Repository(root))


def _private_layout(state_dir: Path) -> bool:
    return (state_dir.name == ".git" and state_dir.parent.name == "state"
            and state_dir.parent.parent.name == ROOT_NAME)


def check_private(state_dir: Path) -> None:
    """Check the private folders without following a link, and keep their ignore file in place."""
    state = state_dir.parent
    if not _folder(state.parent) or not _folder(state, private=True):
        return
    _ignore_file(state)
    # An interrupted migration can leave the moved folder before its permissions are narrowed.
    if _folder(state_dir) and not os.path.lexists(state_dir / MARKER):
        raise _migration_required()
    _folder(state_dir, private=True)


def _ignore_file(folder: Path) -> None:
    path = folder / ".gitignore"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            temporary = folder / f".ignore-{uuid.uuid4().hex}"
            descriptor = os.open(temporary, flags, 0o600)
            try:
                os.write(descriptor, IGNORE)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, path)  # never partly written
            return
        if not stat.S_ISREG(info.st_mode):
            raise _unsafe()
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
            if stream.read(len(IGNORE) + 2).replace(b"\r\n", b"\n") != IGNORE:
                raise _unsafe()
    except OSError:
        raise _unsafe() from None


def _make_folders(main_root: Path, *names: str) -> Path:
    """Create ``codekb/<names>`` without following a link, private below ``codekb``."""
    parts = (ROOT_NAME, *names)
    path = main_root
    if os.name != "posix":
        for depth, part in enumerate(parts):
            path /= part
            with contextlib.suppress(FileExistsError):
                path.mkdir(mode=0o700 if depth else 0o755)
            _folder(path)
        return path
    try:
        current = os.open(main_root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise _unsafe() from None
    try:
        for depth, part in enumerate(parts):
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700 if depth else 0o755, dir_fd=current)
            child = os.open(part, _OPEN_DIRECTORY, dir_fd=current)
            os.close(current)
            current = child
            info = os.fstat(current)
            if depth and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise _unsafe()
            path /= part
    except OSError:
        raise _unsafe() from None
    finally:
        os.close(current)
    return path


def ensure_private(state_dir: Path) -> None:
    """Prepare the private folders before anything is written. Other folders are left alone."""
    if not _private_layout(state_dir):
        return
    main_root = state_dir.parents[2]
    _ignore_file(_make_folders(main_root, "state"))
    if os.path.lexists(state_dir):
        check_private(state_dir)
        return
    _make_folders(main_root, "state", ".git")
    _write_marker(state_dir)


def ensure_drafts(main_root: Path, name: str) -> None:
    _ignore_file(_make_folders(main_root, "drafts"))
    _make_folders(main_root, "drafts", name)


def _write_marker(state_dir: Path) -> None:
    with contextlib.suppress(FileExistsError):
        os.close(os.open(state_dir / MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


# --- migration ---------------------------------------------------------------


def _conflict(message: str, *paths: Path | str) -> StorageError:
    """Name what stands in the way, so that a person can move it aside."""
    named = ", ".join(str(path) for path in paths)
    return StorageError("storage_migration_conflict", f"{message}: {named}. Nothing was overwritten")


def _same_file(one: Path, two: Path) -> bool:
    return one.is_file() and two.is_file() and one.read_bytes() == two.read_bytes()


def _plan_tree(source: Path, target: Path) -> None:
    """Refuse links and different content at the destination, before anything moves."""
    if _is_link(source) or _is_link(target):
        raise _unsafe()
    if source.is_dir():
        if os.path.lexists(target) and not target.is_dir():
            raise _conflict("The new place holds a file where the old one holds a folder", source, target)
        for child in source.iterdir():
            _plan_tree(child, target / child.name)
    elif not source.is_file():
        raise _unsafe()
    elif os.path.lexists(target) and not _same_file(source, target):
        raise _conflict("The new place already holds different content (old, new)", source, target)


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_file(source: Path, target: Path) -> None:
    """Copy across file systems, verify, and only then remove the source."""
    temporary = target.parent / f".migrate-{uuid.uuid4().hex}"
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, stat.S_IMODE(source.stat().st_mode))
        if os.name == "posix":
            _sync(temporary)
        if not _same_file(source, temporary):
            raise _conflict("A copy differs from its source", source, temporary)
        os.replace(temporary, target)
        if os.name == "posix":
            _sync(target.parent)
    finally:
        temporary.unlink(missing_ok=True)
    source.unlink()


def _move(source: Path, target: Path) -> None:
    """Move one planned file or folder. A repeat after an interruption finishes it."""
    if not os.path.lexists(target) and source.lstat().st_dev == target.parent.stat().st_dev:
        os.rename(source, target)
        return
    if source.is_dir():
        with contextlib.suppress(FileExistsError):
            target.mkdir(mode=stat.S_IMODE(source.stat().st_mode))
        for child in sorted(source.iterdir()):
            _move(child, target / child.name)
        source.rmdir()
    elif os.path.lexists(target):
        if not _same_file(source, target):
            raise _conflict("The new place already holds different content (old, new)", source, target)
        source.unlink()
    else:
        _copy_file(source, target)


@contextlib.contextmanager
def _idle(repo: sources.Repository, folders: tuple[Path, ...]) -> Iterator[None]:
    """Hold the locks of runs, queue entries and CodeKB draft jobs, or stop."""
    if os.name != "posix":
        yield
        return
    import fcntl

    held: list[int] = []

    def lock(path: Path, flags: int) -> None:
        descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0))
        held.append(descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        try:
            lock(repo.main_root, os.O_RDONLY)
            for folder in folders:
                for path in (*folder.glob("runs/*/stage.lock"), *folder.glob("dispatch-*.lock")):
                    lock(path, os.O_RDWR)
                for path in folder.glob("codekb/answers/*"):
                    lock(path, os.O_RDONLY)
        except BlockingIOError:
            raise StorageError(
                "storage_migration_busy",
                "A run, a queue entry, a CodeKB draft or another migration is active. Wait for it to end",
            ) from None
        yield
    finally:
        for descriptor in held:
            os.close(descriptor)


def _administrative_dirs(common_dir: Path) -> list[Path]:
    linked = common_dir / "worktrees"
    return [common_dir, *(sorted(path for path in linked.iterdir() if path.is_dir()) if linked.is_dir() else ())]


def _receipt_renames(repo: sources.Repository, known: set[str]) -> list[tuple[Path, Path]]:
    """Publication receipts are named by the SHA-256 of their path, in each worktree's Git folder."""
    listed = sources.git_run(repo.root, "log", "--all", "--reflog", "--pretty=format:", "--name-only", "-z",
                             "--", f":(top){LEGACY_NAME}").stdout
    paths = known | {os.fsdecode(name).strip("\n") for name in listed.split(b"\0")}
    paths |= {f"{LEGACY_NAME}/graphs/graph.json", f"{LEGACY_NAME}/domain/knowledge.json"}
    renames = []
    for directory in _administrative_dirs(repo.common_dir):
        receipts = directory / _PUBLICATIONS
        if not os.path.lexists(receipts):
            continue
        _folder(receipts)
        for legacy in sorted(paths):
            relative = new_path(legacy)
            if relative is None:
                continue
            old, new = (hashlib.sha256(path.encode()).hexdigest() for path in (legacy, relative))
            for suffix in ("", ".baseline"):
                source, target = receipts / (old + suffix), receipts / (new + suffix)
                if os.path.lexists(source):
                    _plan_tree(source, target)
                    renames.append((source, target))
    return renames


def _move_drafts(state_dir: Path, main_root: Path) -> int:
    """Old drafts belong to the main worktree. Their digest is kept with the private records."""
    old = state_dir / "codekb" / "drafts"
    if not _folder(old):
        return 0
    moved = 0
    for source in sorted(old.iterdir()):
        if not _DRAFT_RE.fullmatch(source.name):
            source.unlink()  # a temporary file of a killed write
            continue
        ensure_drafts(main_root, "_main")
        digests = state_dir / "codekb" / "draft-digests"
        with contextlib.suppress(FileExistsError):
            digests.mkdir(mode=0o700)
        record = b'{"schema_version":1,"sha256":"' + hashlib.sha256(source.read_bytes()).hexdigest().encode() + b'"}'
        target = digests / source.name
        if not target.exists():
            temporary = digests / f".{uuid.uuid4().hex}"
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(record)
            os.replace(temporary, target)
        _move(source, main_root / ROOT_NAME / "drafts" / "_main" / source.name)
        moved += 1
    old.rmdir()
    return moved


def migrate(repo: sources.Repository) -> dict[str, Any]:
    """Move an old layout to ``codekb/``. Committed files are staged, never committed. Uses no model."""
    if repo.main_root is None:
        repo.state_dir  # raises the reason
    main_root = repo.main_root
    legacy_private, target = repo.common_dir / LEGACY_PRIVATE, private_dir(main_root)
    for root in {repo.root, main_root}:
        _check_tree(root)
    state = target.parent
    for folder, private in ((state, True), (target, False)):
        _folder(folder, private=private)

    # Everything is checked before anything moves.
    files = _legacy_files(repo.root)
    index = _legacy_index(repo.root)
    if LEGACY_NAME in files or _is_link(repo.root / LEGACY_NAME):
        raise _unsafe()
    if os.path.lexists(repo.root / LEGACY_NAME / ".codekb-previous"):
        raise _conflict("A CodeKB save was interrupted. Resolve it first", repo.root / LEGACY_NAME / ".codekb-previous")
    legacy_paths = set(files) | {path for _, _, path in index}

    def destination(legacy: str) -> str:
        relative = new_path(legacy)
        if legacy.startswith(f"{LEGACY_NAME}/.codekb-new/"):
            relative = f"{ROOT_NAME}/.docs-new/" + legacy.rsplit("/", 1)[1]
        if relative is None:
            raise _conflict("An old artifact folder holds a file that Factory did not make. Move it elsewhere",
                            repo.root / legacy)
        return relative

    moves = {legacy: destination(legacy) for legacy in legacy_paths}
    for legacy in files:
        source = repo.root / legacy
        if not source.is_file() or _is_link(source):
            raise _unsafe()
        for parent in (repo.root / moves[legacy]).parents:
            if parent == repo.root:
                break
            if os.path.lexists(parent):
                _folder(parent)
        _plan_tree(source, repo.root / moves[legacy])
    listed = sources.git_run(repo.root, "ls-files", "--stage", "-z", "--", f":(top){ROOT_NAME}").stdout
    staged = {}
    for record in filter(None, listed.split(b"\0")):
        metadata, _, path = record.partition(b"\t")
        staged[path.decode("utf-8", "surrogateescape")] = tuple(metadata.decode("ascii").split()[:2])
    for mode, oid, legacy in index:
        if staged.get(moves[legacy], (mode, oid)) != (mode, oid):
            raise _conflict("The index holds different content at the old and new path", legacy, moves[legacy])
    operations = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")
    active = [repo.git_dir / name for name in operations if (repo.git_dir / name).exists()]
    if index and active:
        raise _conflict("A Git operation is active. Finish it first", *active)
    if (repo.git_dir / "dark-factory-codekb.owner").exists():
        raise _conflict("A CodeKB save was interrupted. Run factory codekb status with the previous version first",
                        repo.git_dir / "dark-factory-codekb.owner")
    has_private = os.path.lexists(legacy_private)
    if has_private:
        _folder(legacy_private)
        _plan_tree(legacy_private, target)
    receipts = _receipt_renames(repo, legacy_paths)

    pending = os.path.lexists(target) and not os.path.lexists(target / MARKER)
    if not (files or index or has_private or receipts or pending
            or os.path.lexists(target / "codekb" / "drafts")):
        return {"status": "nothing_to_migrate", "moved": [], "drafts": 0}

    with _idle(repo, (legacy_private, target)):
        _ignore_file(_make_folders(main_root, "state"))
        (target / MARKER).unlink(missing_ok=True)  # until the end, nothing uses a half-moved folder
        if has_private:
            _move(legacy_private, target)
        _make_private_after_move(target)
        drafts = _move_drafts(target, main_root)
        for source, renamed in receipts:
            _move(source, renamed)
        if index:
            zero = "0" * len(index[0][1])
            lines = "".join(f"{mode} {oid}\t{moves[legacy]}\n0 {zero}\t{legacy}\n" for mode, oid, legacy in index)
            sources.git_run(repo.root, "update-index", "--add", "--index-info",
                            input_data=lines.encode("utf-8", "surrogateescape"))
        for legacy in files:
            (repo.root / moves[legacy]).parent.mkdir(parents=True, exist_ok=True)
            _move(repo.root / legacy, repo.root / moves[legacy])
        for directory, _, _ in os.walk(repo.root / LEGACY_NAME, topdown=False):
            with contextlib.suppress(OSError):
                os.rmdir(directory)  # only when empty
        _write_marker(target)
    return {"status": "migrated", "moved": sorted(moves.values()), "drafts": drafts,
            "private": "codekb/state" if has_private else "unchanged",
            "next_action": "Review git status and commit the staged files. Factory did not commit them."}


def _make_private_after_move(target: Path) -> None:
    """The old private folder may be readable by others, since it was inside the Git folder."""
    with contextlib.suppress(FileExistsError):
        target.mkdir(mode=0o700)
    _folder(target)
    if os.name == "posix":
        os.chmod(target, 0o700)
