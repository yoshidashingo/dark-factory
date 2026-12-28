"""List related tests without executing them. Run with -I from a trusted tool checkout."""

import argparse
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
from factory import knowledge, sources, state, workflow


PLANNER = "scripts/plan_related_tests.py"
MODULE = re.compile(r"test_[A-Za-z0-9_]+")
TEST_PATH = re.compile(rf"tests/({MODULE.pattern})\.py")
REGULAR = {"100644", "100755"}
# Tighten the fallback even when an earlier base predates a mapping.
VERIFICATION_CONTROLS = {
    PLANNER, "scripts/factory_verify.py", "plugins/factory/factory/self_host.py",
    "tests/test_local_ci_contract.py", "tests/test_workflow.py",  # Shared FixtureAgents and recipe.
    "plugins/factory/factory/knowledge.py", "plugins/factory/factory/sources.py",
    "plugins/factory/factory/state.py", "plugins/factory/factory/workflow.py",
}
# Keep this a literal. The planner reads the reviewed base blob, never the head's map.
TEST_MAP = {
    "plugins/factory/factory/branch.py": ["test_branch", "test_workflow"],
    "plugins/factory/factory/cli.py": ["test_cli", "test_operator_scripts"],
    "plugins/factory/factory/knowledge.py": ["test_source_knowledge", "test_source_workflow", "test_operator_scripts"],
    "plugins/factory/factory/knowledge_trace.py": ["test_knowledge_trace"],
    "plugins/factory/factory/risk.py": [
        "test_change_risk", "test_risk_approval", "test_recipe_approval", "test_receipt_recovery"
    ],
    "plugins/factory/factory/self_host.py": ["test_self_host_policy", "test_self_host_runner"],
    "plugins/factory/factory/sources.py": [
        "test_sources", "test_source_workflow", "test_change_risk", "test_operator_scripts"
    ],
    "plugins/factory/factory/state.py": [
        "test_state", "test_failure_classification", "test_risk_approval", "test_operator_scripts"
    ],
    "plugins/factory/factory/workflow.py": [
        "test_workflow", "test_business_workflow", "test_issue_scope_workflow",
        "test_risk_approval", "test_operator_scripts"
    ],
    "tests/test_workflow.py": ["test_operator_scripts"],
    "scripts/factory_eval.py": ["test_factory_eval", "test_factory_review_eval", "test_mutation_check"],
    "scripts/factory_recipe_check.py": ["test_operator_scripts"],
    "scripts/factory_review_eval.py": ["test_factory_review_eval", "test_operator_scripts"],
}


def git(*args, limit=4096):
    """Read bounded plumbing output without checkout, replacement objects or a lazy fetch."""
    with subprocess.Popen(
        ["git", "--no-replace-objects", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
    ) as process:
        data = process.stdout.read(limit + 1)
        if len(data) > limit:
            process.kill()
            raise ValueError("Git output exceeds limit")
        if process.wait():
            raise ValueError("Git read failed")
    return data.decode("utf-8")


def tree(sha):
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise ValueError("Expected full commit SHA")
    if git("rev-parse", "--verify", sha + "^{commit}").strip() != sha:
        raise ValueError("Expected commit identity")
    records = git("ls-tree", "--full-tree", "-rz", sha, limit=4 << 20)
    files = {}
    keys = set()
    for record in records.split("\0")[:-1]:
        metadata, path = record.split("\t", 1)
        mode, _, oid = metadata.split()
        key = sources._windows_collision_key(path)
        if (key in keys or not sources._safe_relative_path(path) or not path.isprintable()
                or sources._is_sensitive_path(path)
                or any(sources._windows_component_violations(part) for part in path.split("/"))):
            raise ValueError("Invalid or conflicting repository path")
        keys.add(key)
        files[path] = (mode, oid)
    return files


def reviewed_map(files):
    mode, oid = files[PLANNER]
    if mode not in REGULAR:
        raise ValueError("Missing regular planner")
    source = git("cat-file", "blob", oid, limit=128 << 10)
    # Locate the actual top-level assignment, never a decoy inside a string or function.
    literals = [
        stmt.value for stmt in ast.parse(source).body
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "TEST_MAP"
    ]
    if len(literals) != 1:
        raise ValueError("Missing or ambiguous map")
    node = literals[0]
    if not isinstance(node, ast.Dict):
        raise ValueError("Expected map literal")
    mapping = ast.literal_eval(node)
    if len(mapping) != len(node.keys) or not mapping:
        raise ValueError("Invalid map")
    for path, modules in mapping.items():
        if (not isinstance(path, str) or not sources._safe_relative_path(path)
                or not isinstance(modules, list) or not modules
                or not all(isinstance(m, str) and MODULE.fullmatch(m) for m in modules)):
            raise ValueError("Invalid test mapping")
    return mapping


def graph_additions(run_id, base, changed, unresolved):
    store = state.Store(sources.Repository(Path.cwd()).state_dir)
    analysis = store.get_artifact(run_id, "analyze")
    graph = store.get_artifact(run_id, "graph")
    workflow._validate_graph_review_artifact(graph, analysis, base)
    impact = knowledge.impact_analysis(graph, changed, max_depth=20)
    summary = graph["summary"]
    if (analysis["summary"]["omitted_files"] or summary["omitted_edges"]
            or summary.get("python_omissions", {}).get("total", 1)
            or impact["missing_paths"] or impact["omissions"]):
        unresolved.add("graph_incomplete")
    reached = {"file:" + item["path"] for item in impact["impacted"]}
    if any(edge["target"] in reached and edge["source"] not in reached for edge in graph["edges"]):
        unresolved.add("graph_depth_limit")
    return [item["path"] for item in impact["test_suggestions"]]


def plan(base, head, graph_run):
    before, after = tree(base), tree(head)
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    unresolved = set()
    reasons = {}

    def add(module, reason):
        path = f"tests/{module}.py"
        if after.get(path, (None,))[0] not in REGULAR:
            unresolved.add("missing_test:" + path)
            return
        reasons.setdefault(module, set()).add(reason)

    try:
        mapping = reviewed_map(before)
    except (KeyError, ValueError, SyntaxError, TypeError, RecursionError):
        unresolved.add("base_map_unavailable")
        mapping = {}

    for path in changed:
        if path not in before:
            add("test_self_host_policy", "added:" + path)
        if path in before and path in after and before[path][0] != after[path][0]:
            unresolved.add("mode_change:" + path)
        if path not in after:
            unresolved.add("deleted_or_renamed:" + path)
        if any(path in files and files[path][0] not in REGULAR for files in (before, after)):
            unresolved.add("unsupported_entry:" + path)
        if path in VERIFICATION_CONTROLS:
            unresolved.add("verification_control:" + path)
        test = TEST_PATH.fullmatch(path)
        if test:
            add(test[1], "changed:" + path)
        elif path not in mapping:
            unresolved.add("unmapped:" + path)
        for module in mapping.get(path, ()):
            add(module, "base_map:" + path)

    if graph_run is not None:
        try:
            for path in graph_additions(graph_run, base, changed, unresolved):
                match = TEST_PATH.fullmatch(path)
                if match:
                    add(match[1], "graph:" + path)
                elif path.endswith(".py"):
                    unresolved.add("unsupported_graph_test")
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            unresolved.add("graph_unavailable")

    if not reasons:
        unresolved.add("no_candidates")
    return {
        "base": base, "head": head, "changed_paths": changed, "graph_run": graph_run,
        "candidates": sorted(reasons), "reasons": {m: sorted(items) for m, items in reasons.items()},
        "unresolved": sorted(unresolved), "full_required": bool(unresolved), "executed": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--graph-run")
    args = parser.parse_args()
    try:
        if args.graph_run is not None and not re.fullmatch(r"[0-9a-f]{32}", args.graph_run):
            raise ValueError("Expected run ID")
        result = plan(args.base, args.head, args.graph_run)
    except (ValueError, OSError):
        print(json.dumps({"executed": False, "full_required": True, "unresolved": ["invalid_input_or_tree"]}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
