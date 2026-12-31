#!/usr/bin/env python3
"""Validate an external operator recipe without starting a container."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "factory"
_REQUIRED_CATEGORIES = ("static", "acceptance", "red_team")
_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_CANDIDATE_CHECK_ID = "recipe-check"


class _DuplicateJsonKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _safe_check_ids(document: Any) -> list[str]:
    if not isinstance(document, dict) or not isinstance(document.get("checks"), list):
        return []
    values = [
        item["id"]
        for item in document["checks"]
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and _CHECK_ID_RE.fullmatch(item["id"])
    ]
    return list(dict.fromkeys(values))


def _duplicate_ids(document: Any) -> list[str]:
    if not isinstance(document, dict) or not isinstance(document.get("checks"), list):
        return []
    values = [
        item["id"]
        for item in document["checks"]
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and _CHECK_ID_RE.fullmatch(item["id"])
    ]
    counts = Counter(values)
    return list(dict.fromkeys(item for item in values if counts[item] > 1))


def _categories(document: Any) -> set[str]:
    if not isinstance(document, dict) or not isinstance(document.get("checks"), list):
        return set()
    return {
        item["category"]
        for item in document["checks"]
        if isinstance(item, dict) and item.get("category") in _REQUIRED_CATEGORIES
    }


def _emit(result: dict[str, Any], code: int) -> int:
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    return code


def check_recipe(repo_path: str | Path, recipe_path: str | Path) -> tuple[dict[str, Any], int]:
    errors: list[str] = []
    missing_categories = list(_REQUIRED_CATEGORIES)
    check_ids: list[str] = []
    duplicate_ids: list[str] = []

    try:
        repo_lexical = Path(os.path.abspath(os.fspath(repo_path)))
        recipe_lexical = Path(os.path.abspath(os.fspath(recipe_path)))
        from factory.sources import Repository

        repo = Repository(repo_path)
        repo_root = repo.root
        recipe_candidate = Path(recipe_path).expanduser()
        if recipe_candidate.is_symlink():
            raise ValueError
        recipe = recipe_candidate.resolve(strict=True)
        if not recipe.is_file() or _inside(recipe_lexical, repo_lexical) or _inside(recipe, repo_root):
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        result = {
            "accepted": False,
            "candidate_check_id": _CANDIDATE_CHECK_ID,
            "check_ids": check_ids,
            "duplicate_check_ids": duplicate_ids,
            "errors": ["invalid_path_or_recipe_location"],
            "missing_categories": missing_categories,
        }
        return result, 1

    from factory import branch, preview

    try:
        with recipe.open("rb") as source:
            raw = source.read(preview.MAX_RECIPE_BYTES + 1)
    except OSError:
        raw = b""
        errors.append("recipe_unreadable")
    if len(raw) > preview.MAX_RECIPE_BYTES:
        errors.append("recipe_too_large")
        document: Any = None
    elif raw:
        try:
            document = json.loads(
                raw.decode("utf-8", "strict"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (_DuplicateJsonKey, UnicodeError, ValueError, json.JSONDecodeError, RecursionError):
            document = None
            errors.append("invalid_recipe_json")
    else:
        document = None

    check_ids = _safe_check_ids(document)
    duplicate_ids = _duplicate_ids(document)
    categories = _categories(document)
    missing_categories = [item for item in _REQUIRED_CATEGORIES if item not in categories]
    if missing_categories:
        errors.append("missing_required_categories")
    if duplicate_ids:
        errors.append("duplicate_check_ids")

    diagnostic: dict[str, Any] = {}
    if not errors:
        try:
            preview.load_recipe(recipe, repo_root)
        except preview.RecipeError as exc:
            # Same field/position/limit-only diagnostic contract as the Factory CLI.
            errors.append("invalid_recipe")
            diagnostic["recipe_error"] = f"{exc}."
        except preview.PreviewError:
            errors.append("invalid_recipe")

    if not errors:
        diagnostic["revision"] = repo.revision
        try:
            diagnostic["snapshot_capacity"] = branch.check_snapshot_capacity(repo, repo.revision)
        except branch.SnapshotCapacityError as exc:
            errors.append("snapshot_capacity_exceeded")
            diagnostic["snapshot_capacity"] = exc.snapshot_capacity
        except branch.BranchError:
            errors.append("snapshot_capacity_unavailable")

    result = {
        **diagnostic,
        "accepted": not errors,
        "candidate_check_id": _CANDIDATE_CHECK_ID,
        "check_ids": check_ids,
        "duplicate_check_ids": duplicate_ids,
        "errors": list(dict.fromkeys(errors)),
        "missing_categories": missing_categories,
    }
    return result, 0 if not errors else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate an external operator recipe without starting Docker."
    )
    parser.add_argument("--repo", required=True, help="target repository directory")
    parser.add_argument("--recipe", required=True, help="operator recipe JSON outside the repository")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(PLUGIN_ROOT))
    result, code = check_recipe(args.repo, args.recipe)
    return _emit(result, code)


if __name__ == "__main__":
    # The isolated launcher and scoped self-host refuse extra files in the plugin.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(PLUGIN_ROOT))  # the packager rewrites it for installed copies
    from factory import check_python

    check_python()
    raise SystemExit(main())
