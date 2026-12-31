"""Starter files for a repository that has no code yet.

The files are fixed templates that Factory writes itself, outside the model's edit
path. Nothing is overwritten, staged or committed, and only a license holder name
comes from outside.
"""
from __future__ import annotations

import contextlib
import datetime
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import sources

LANGUAGES = ("python", "node", "none")
_MAX_HOLDER_CHARS = 100
_WORKFLOW = ".github/workflows/tests.yml"
_AGENTS, _CLAUDE, _README, _LICENSE = "AGENTS.md", "CLAUDE.md", "README.md", "LICENSE.txt"
TARGETS = (".gitignore", ".gitattributes", ".editorconfig", _README, _AGENTS, _CLAUDE,
           "pyproject.toml", "package.json", _WORKFLOW, _LICENSE)
# Another file of the same kind, whatever its suffix, makes ours unnecessary.
_VARIANTS = {_README: ("readme",), _LICENSE: ("license", "licence", "copying", "unlicense")}
_DOCUMENT_SUFFIXES = ("", ".md", ".markdown", ".rst", ".adoc", ".txt")

_GITIGNORE = {
    "none": ".DS_Store\n.env\n",
    "python": ".DS_Store\n.env\n__pycache__/\n*.py[cod]\n.venv/\ndist/\nbuild/\n",
    "node": ".DS_Store\n.env\nnode_modules/\ndist/\n",
}
_EDITORCONFIG = """root = true

[*]
charset = utf-8
end_of_line = lf
insert_final_newline = true
trim_trailing_whitespace = true
indent_style = space
indent_size = 2

[*.py]
indent_size = 4
"""
_README_TEXT = """# このプロジェクト

## 目的

未決

## 使う人

未決

## 最初の機能

未決

## 未決

- 目的、使う人、最初の機能
"""
_AGENTS_TEXT = """# 開発の決まり

- 目的と決めていないことは `README.md` に書きます。
- 変更は小さく分け、テストを一緒に書きます。
- 秘密の値はコミットしません。
"""
_AGENTS_TESTS = {
    "none": "",
    "python": "- テストは `tests/` の直下に `test_*.py` として置き、`python -m unittest discover -s tests` で動かします。\n",
    "node": "- テストは `node --test` で動かします。\n",
}
_MANIFESTS = {
    "python": ("pyproject.toml",
               '[project]\nname = "app"\nversion = "0.0.0"\nrequires-python = ">=3.12"\n'),
    "node": ("package.json",
             '{\n  "private": true,\n  "scripts": {\n    "test": "node --test"\n  }\n}\n'),
}
_WORKFLOW_HEAD = """name: Tests

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
"""
_WORKFLOW_STEPS = {
    # Tests go directly in tests/. Without it, discovery starts at the root. Exit 5
    # means that no test ran, which is accepted only when there is no test file.
    "python": """      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0
        with:
          python-version: "3.12"
      - run: |
          rc=0
          if [ -d tests ]; then
            python -m unittest discover -s tests || rc=$?
          else
            python -m unittest discover || rc=$?
          fi
          if [ "$rc" -eq 5 ] && [ -z "$(find . -name 'test*.py' -print -quit)" ]; then
            rc=0
          fi
          exit "$rc"
""",
    "node": """      - run: |
          if [ -f package.json ]; then
            npm test
          else
            node --test
          fi
""",
}
_MIT = """MIT License

Copyright (c) {year} {holder}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


class ScaffoldError(ValueError):
    """A refused request. The message is fixed text without repository content."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class Options:
    language: str = "none"
    manifest: bool = False
    ci: bool = False
    license_holder: str | None = None
    skip: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    root: Path
    create: tuple[tuple[str, str], ...]
    skipped: tuple[tuple[str, str], ...]

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.create]

    def details(self) -> str:
        """Every path and its exact content, for the person who confirms."""
        parts = [f"=== create {path} ===\n{content}" for path, content in self.create]
        parts += [f"=== not created: {path} ({reason}) ===\n" for path, reason in self.skipped]
        return "".join(parts)


def options(*, language: str | None, manifest: bool, ci: bool, license_name: str | None,
            license_holder: str | None, skip: Iterable[str], apply: bool) -> Options:
    def refuse(message: str) -> ScaffoldError:
        return ScaffoldError("invalid_arguments", message)

    if apply and language is None:
        raise refuse("--apply needs --language python, node or none")
    language = language or "none"
    if (manifest or ci) and language == "none":
        raise refuse("--manifest and --ci need --language python or node")
    if (license_name is None) != (license_holder is None):
        raise refuse("--license and --license-holder are used together")
    if license_holder is not None:
        license_holder = license_holder.strip()
        if not license_holder or len(license_holder) > _MAX_HOLDER_CHARS or not license_holder.isprintable():
            raise refuse(f"--license-holder needs 1 to {_MAX_HOLDER_CHARS} printable characters on one line")
    skip = tuple(skip)
    if set(skip) - set(TARGETS):
        raise refuse("--skip takes a path from the list of starter files")
    return Options(language, manifest, ci, license_holder, skip)


def templates(language: str, *, manifest: bool = False, ci: bool = False,
              holder: str | None = None) -> dict[str, str]:
    """Return path and content of the selected files, in the order they are written."""
    files = {
        ".gitignore": _GITIGNORE[language],
        ".gitattributes": "* text=auto eol=lf\n",
        ".editorconfig": _EDITORCONFIG,
        _README: _README_TEXT,
        _AGENTS: _AGENTS_TEXT + _AGENTS_TESTS[language],
        _CLAUDE: f"@{_AGENTS}\n",
    }
    if manifest:
        path, content = _MANIFESTS[language]
        files[path] = content
    if ci:
        files[_WORKFLOW] = _WORKFLOW_HEAD + _WORKFLOW_STEPS[language]
    if holder is not None:
        files[_LICENSE] = _MIT.format(year=datetime.date.today().year, holder=holder)
    return files


def _key(path: str) -> str:
    return "/".join(sources._windows_collision_key(part) for part in path.split("/"))


def _paths(root: Path, *arguments: str) -> list[str]:
    raw = sources.git_run(root, "ls-files", "-z", *arguments).stdout
    return [os.fsdecode(name) for name in raw.split(b"\0") if name]


def _root(repo_path: Path | str) -> tuple[Path, str | None]:
    """Return the worktree and its commit, or None before the first commit.

    A damaged HEAD and an unborn branch beside other history stay refused.
    """
    try:
        repo = sources.Repository(repo_path)
    except sources.InitialCommitRequired:
        found = sources.git_run(Path(repo_path), "rev-parse", "--show-toplevel").stdout
        return Path(os.fsdecode(found.rstrip(b"\r\n"))).resolve(strict=True), None
    return repo.root, repo.revision


def _is_starter_or_document(path: str) -> bool:
    """Tell whether an existing path can stand in a repository that has no code."""
    if sources.is_generated_asset_path(path) or path.rsplit("/", 1)[-1] == ".DS_Store":
        return True
    key = _key(path)
    for target in TARGETS:
        # A file or link where a folder is needed is reported as a skipped parent.
        if _key(target) == key or _key(target).startswith(key + "/"):
            return True
    if "/" in key:
        return False
    suffix = key[key.rfind("."):] if "." in key else ""
    return suffix in _DOCUMENT_SUFFIXES and any(
        key.startswith(prefix) for prefixes in _VARIANTS.values() for prefix in prefixes)


def _require_no_code(root: Path, revision: str | None) -> None:
    refused = ScaffoldError(
        "repository_has_code",
        "Starter files are only for a repository with no commit, or with README.md as its only committed "
        "file, and with no other files outside .gitignore",
    )
    if revision is not None:
        tree = sources.git_run(root, "ls-tree", "-r", "-z", "--full-tree", revision).stdout
        for record in filter(None, tree.split(b"\0")):
            metadata, _, name = record.partition(b"\t")
            path = os.fsdecode(name)
            if not sources.is_generated_asset_path(path) and (
                    path != _README or metadata.split()[0] not in (b"100644", b"100755")):
                raise refused
    for path in _paths(root, "--cached", "--others", "--exclude-standard"):
        # A committed README.md is in the index too; any other committed name was refused above.
        if not _is_starter_or_document(path):
            raise refused


def _names(folder: Path, prefix: str, index: list[str]) -> set[str]:
    """Return the entry names that the folder and the index hold below ``prefix``."""
    names = set(os.listdir(folder)) if folder.is_dir() and not folder.is_symlink() else set()
    depth = prefix.count("/")
    for path in index:
        if _key(path).startswith(_key(prefix)):
            names.add(path.split("/")[depth])
    return names


def _blocked(root: Path, path: str, index: list[str]) -> str | None:
    """Return why ``path`` cannot be created without touching something that exists."""
    parts = path.split("/")
    folder, prefix = root, ""
    for position, part in enumerate(parts):
        names = _names(folder, prefix, index)
        matches = {name for name in names if _key(name) == _key(part)}
        if matches - {part}:
            return "name_collision"
        folder /= part
        prefix += part
        if position == len(parts) - 1:
            break
        if matches:
            try:
                mode = folder.lstat().st_mode
            except FileNotFoundError:
                mode = None  # only the index holds it
            if mode is not None and stat.S_ISLNK(mode):
                return "parent_is_link"
            if mode is not None and not stat.S_ISDIR(mode) or prefix in index:
                return "parent_not_directory"
        prefix += "/"
    if matches:
        return "exists"
    if len(parts) == 1:
        top = [_key(name) for name in _names(root, "", index)]
        if any(name.startswith(prefix) for name in top for prefix in _VARIANTS.get(path, ())):
            return "variant_exists"
    return None


def _is_exact_file(root: Path, name: str) -> bool:
    return name in os.listdir(root) and stat.S_ISREG((root / name).lstat().st_mode)


def plan(repo_path: Path | str, selected: Options = Options()) -> Plan:
    """Tell what would be created and what would be left alone. Writes nothing."""
    root, revision = _root(repo_path)
    _require_no_code(root, revision)
    index = _paths(root, "--cached")
    create: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    wanted = templates(selected.language, manifest=selected.manifest, ci=selected.ci,
                       holder=selected.license_holder)
    for path, content in wanted.items():
        reason = _blocked(root, path, index)
        if reason is None and path in selected.skip:
            reason = "skipped_by_option"
        if (reason is None and path == _CLAUDE and _AGENTS not in dict(create)
                and not _is_exact_file(root, _AGENTS)):
            reason = "agents_md_not_available"  # it would point to a file that is not there
        if reason is None:
            create.append((path, content))
        else:
            skipped.append((path, reason))
    return Plan(root, tuple(create), tuple(skipped))


def require_writable_platform() -> None:
    if os.name != "posix" or os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise sources.UnsupportedPlatformError(
            "Writing starter files needs macOS or Linux, where a link cannot redirect the write")


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]


def _create(root: Path, path: str, data: bytes) -> None:
    """Create one new file without following a link; remove it again if it stays half written."""
    *folders, name = path.split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in folders:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o755, dir_fd=current)
            child = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = child
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                             dir_fd=current)
        try:
            try:
                _write_all(descriptor, data)
            finally:
                os.close(descriptor)
        except BaseException:
            os.unlink(name, dir_fd=current)
            raise
    finally:
        os.close(current)


def write(planned: Plan) -> tuple[list[str], list[str]]:
    """Create the planned files. Return the created paths and those that were not created."""
    created: list[str] = []
    for path, content in planned.create:
        try:
            _create(planned.root, path, content.encode("utf-8"))
        except OSError:
            break
        created.append(path)
    return created, planned.paths[len(created):]


def start_hint(repo_path: Path | str) -> dict | None:
    """Return what ``start`` shows for a repository without code. Any problem means no hint."""
    try:
        planned = plan(repo_path)
    except Exception:  # the hint must never change how start itself ends
        return None
    if not planned.create:
        return None
    return {"missing": planned.paths,
            "command": ["factory", "scaffold", "--repo", "<PATH>", "--language", "<python|node|none>"]}
