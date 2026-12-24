"""Follow the requirements of a split issue to one integrated commit. Read-only.

A child counts only with its own evidence: a run of that exact issue, or its
committed issue asset. Requirement, criterion and check IDs repeat between
issues, so none of them is ever compared without the child it belongs to.
Anything that cannot be shown stays open with a reason.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import delivery, domain_knowledge, issue_intake, issue_refine, knowledge, preview, sources
from .state import _MAX_REVIEW_IDS, STAGES, StateError, Store

_DIGEST = issue_refine._digest
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DRAFT_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}\Z")
MAX_EVIDENCE = 32
_UNREADABLE = (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error)

# Worst first. The first status that applies to a requirement is shown.
NEXT_CHECK = {
    "integration_check_failed": ("Fix the regression, then verify the new integration commit. "
                                 "If the failure had another cause, see the line about the run."),
    "check_failed": "Fix the child and verify it again.",
    "unassigned": "Name the issue that carries out this draft, or cover the requirement.",
    "exclusion_unconfirmed": "Give a reason and an approved decision that names the requirement ID.",
    "mapping_outdated": "Review the changed draft, then record its current draft_sha256.",
    "evidence_missing": "Supply the child's own run or commit its issue asset.",
    "partially_approved": "Finish verification and approval. Checks have not been accepted yet.",
    "integration_unconfirmed": "Record an approved decision that names how the child was integrated.",
    "not_integrated": "Integrate the child's verified commit.",
    "reverification_pending": "Run the same checks on the integration commit.",
    "result_unconfirmed": ("Ask where the run is stored, or run the checks here on the integration commit. "
                           "If the images differ, see the line about the image."),
    "joint_check_missing": ("Declare a joint check that is no child's own check, or name an approved decision "
                            "as the line about the joint check says."),
    "met": "None.",
    "excluded": "None. Not counted as met.",
}
_ORDER = list(NEXT_CHECK)
_RESULT = {"passed": "met", "failed": "integration_check_failed", "pending": "reverification_pending",
           "unconfirmed": "result_unconfirmed"}
LIMITS = [
    "This tool cannot judge what a check covers. Review that a joint check exercises the children together.",
    "Failures are searched only in the runs stored on this computer.",
    "An earlier attempt of a run keeps only the IDs of the checks that failed on its own candidate, "
    "and no results on its base commit.",
]
MAX_LOCAL_FAILURES = 100
# Evidence that no run on this computer supports. Anyone can write such a file.
UNSIGNED = {"receipt": "integrity_only", "committed_asset": "unsigned_asset"}


def _object(value: Any, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
        raise ValueError("Invalid integration query fields")
    return value


def _items(value: Any, limit: int = MAX_EVIDENCE) -> list:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("Invalid integration query list")
    return value


def _strings(value: Any, limit: int = 64) -> list[str]:
    if any(not isinstance(v, str) for v in _items(value, limit)) or len(set(value)) != len(value):
        raise ValueError("Invalid integration query names")
    return value


def _worst(statuses: Any) -> str:
    return min(statuses, key=_ORDER.index)


def _split(value: Any) -> tuple[list[dict], dict[str, dict], str]:
    """Recompute the requirements and their coverage from the request itself."""
    value = issue_refine._unix_newlines(_object(value, {"request", "issues"}, {"exclusions"}))
    drafts: dict[str, dict] = {}
    for item in _items(value["issues"], 16):
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not _DRAFT_ID.fullmatch(item["id"]) or item["id"] in drafts):
            raise ValueError("Invalid split draft")
        drafts[item["id"]] = item
    if not drafts:
        raise ValueError("Split has no drafts")
    mapping = {ident: _strings(item.get("covers", [])) for ident, item in drafts.items()}
    requirements = issue_refine._requirements(issue_refine._request(value["request"]))
    reasoned, unexplained, confirmations, seen = [], set(), {}, set()
    known = {r["id"] for r in requirements}
    for item in _items(value.get("exclusions", []), len(requirements)):
        _object(item, {"requirement"}, {"reason", "confirmation"})
        ident = item["requirement"]
        if not isinstance(ident, str) or ident in seen or ident not in known:
            raise ValueError("Invalid requirement exclusion")
        seen.add(ident)
        if not isinstance(item.get("reason", ""), str) or not item.get("reason", "").strip():
            unexplained.add(ident)
            continue
        reasoned.append({"requirement": ident, "reason": item["reason"]})
        confirmations[ident] = item.get("confirmation")
    coverage = issue_refine._coverage(requirements, mapping, reasoned, True)["requirements"]
    if any(item["covered_by"] for item in coverage if item["id"] in unexplained):
        raise ValueError("A requirement cannot be both covered and excluded")
    for item in coverage:
        if item["id"] in unexplained:
            item["excluded_reason"] = item["confirmation"] = None
        elif "excluded_reason" in item:
            item["confirmation"] = confirmations[item["id"]]
    return coverage, drafts, _DIGEST([requirements, list(drafts.values()), value.get("exclusions", [])])


class _Decisions:
    """Approved decisions of the pinned commit. ``domain apply`` asked a person for each."""

    def __init__(self, repo: sources.Repository):
        graph = domain_knowledge.committed(repo)
        stale = set(domain_knowledge.stale_items(repo, graph)["nodes"])
        self.texts = {n["id"]: n["text"] for n in graph["nodes"]
                      if n["kind"] == "decision" and n["status"] == "active" and n["id"] not in stale}

    def states(self, ident: Any, words: tuple[str, ...], *values: str) -> bool:
        """Tell whether one line of that decision reads ``word: ...`` and names every value.

        The fixed first word keeps a decision that only mentions the same IDs,
        for example to require them, from being taken for this statement.
        """
        text = self.texts.get(ident, "") if isinstance(ident, str) else ""
        return any(
            re.match(r"\s*(?:" + "|".join(words) + r")\s*[:：]", line, re.I) and all(
                re.search(r"(?<![A-Za-z0-9_./#-])" + re.escape(v) + r"(?![A-Za-z0-9_-])", line, re.I)
                for v in values)
            for line in text.splitlines())


def _definitions(recipe: Any) -> dict[str, tuple[str, str]]:
    """Digest each check twice: as evidence, and as a bare command.

    A result replaces another only when everything that can change it is equal,
    so the first digest leaves out names and reporting fields alone. A copied
    check is found by its command, whatever its category, time limit, metadata
    or preview settings are.
    """
    recipe = preview.normalize_recipe(recipe)
    server = {k: recipe[k] for k in ("image", "argv", "port", "health_path")}
    reporting = {"id", "description", "category", "diagnostic_ids", "baseline_mode", "regression_paths"}
    return {c["id"]: (_DIGEST([server, {k: v for k, v in c.items() if k not in reporting}]), _DIGEST(c["argv"]))
            for c in recipe["checks"]}


def _image(pinned: dict) -> str | None:
    """Return the image that the checks really ran in. A tag in the recipe can move to another one."""
    health = pinned.get("health")
    value = health.get("image_id") if isinstance(health, dict) else None
    return value if isinstance(value, str) and preview._IMAGE_ID_RE.fullmatch(value) else None


def _load_run(store: Store, run_id: Any) -> tuple[dict | None, str]:
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Invalid run ID")
    try:
        store.run_dir(run_id)
    except StateError:
        return None, "unavailable"
    try:
        return store.load(run_id), "read"
    except _UNREADABLE:
        return None, "damaged"


def _artifact(store: Store, run_id: str, stage: str) -> dict | None:
    """Return an artifact only while it is passed, unchanged and approved."""
    try:
        return store.get_artifact(run_id, stage)
    except StateError:
        return None


def _run_checks(state: dict) -> dict[str, dict]:
    """Return the saved check records of a finished verification of the current preview."""
    record = state["stages"]["verify"]
    history = record.get("history") or [{}]
    current = state["stages"]["preview"].get("artifact_sha256")
    if (record.get("status") not in {"passed", "blocked"} or current is None
            or (history[-1].get("prerequisites") or {}).get("preview") != current):
        return {}
    records = {c["id"]: c for c in state["checks"].get("verify", [])}
    result = {}
    for ident, item in records.items():
        kind, _colon, check = ident.partition(":")
        if kind == "test":
            # A check that failed when it was repeated on the candidate did not pass.
            repeated = records.get("regression:" + check, item)
            result[check] = dict(item, passed=item["passed"] is True and repeated["passed"] is True)
    return result


def _earlier_attempts(state: dict, usable: bool, bound: str, compares: bool) -> tuple[set[str], int]:
    """Return the checks that failed in the other attempts, and how many of them saved too little to tell.

    A retry replaces the check records. The history keeps a bounded list of
    failed IDs, for the candidate only, and names the preview they belong to.
    ``compares`` tells whether the current recipe checks the base commit at all.
    """
    history = state["stages"]["verify"].get("history") or []
    current = {s: state["stages"][s].get("artifact_sha256") for s in ("spec", "implement", "preview")}
    failed, unrecorded = set(), 0
    for entry in history[:-1] if usable else history:
        before = entry.get("prerequisites") or {}
        if bound == "candidate" and before.get("implement", current["implement"]) != current["implement"]:
            continue  # other code, so another commit
        if bound == "baseline" and not compares and before.get("spec") == current["spec"]:
            continue  # the specification fixes the recipe, so the base commit was never checked
        ids = entry.get("failed_check_ids")
        if bound == "candidate" and ids is not None and before.get("preview") == current["preview"]:
            failed |= {i.partition(":")[2] for i in ids if i.startswith(("test:", "regression:"))}
            unrecorded += len(ids) >= _MAX_REVIEW_IDS
        else:
            unrecorded += 1
    return failed, unrecorded


def _only_checks_failed(state: dict) -> bool:
    """Tell whether nothing but configured checks blocked an otherwise accepted verification."""
    failed = [c.get("id") for c in state["checks"].get("verify", []) if c.get("passed") is not True]
    return (state["stages"]["verify"].get("status") == "blocked" and bool(failed)
            and all(str(i).startswith(("test:", "regression:")) for i in failed)
            and state["reviews"].get("verify", {}).get("reviewer_verdict") == "PASS"
            and Store.operator_approval_status(state, "verify") == "not_required")


def _run_issue(state: dict) -> str | None:
    try:
        owner, name, number, _url = issue_intake._issue_identity(state.get("issue"))
    except issue_intake.IssueIntakeError:
        return None
    return f"{owner}/{name}#{number}"


def _run_evidence(store: Store, state: dict) -> dict:
    """Project the approved stages of one run to IDs and digests."""
    run_id = state["run_id"]
    stages = STAGES[STAGES.index("requirements"):STAGES.index("verify") + 1]
    artifacts: dict[str, dict] = {}
    for stage in stages:
        artifact = _artifact(store, run_id, stage)
        if artifact is None:
            break
        artifacts[stage] = artifact
    result = {"source": "local_run", "run_id": run_id, "through": next(reversed(artifacts), None),
              "requirements": [], "criteria": [], "checks": {}, "failed": [],
              "commit": None, "recipe_sha256": None, "definitions": None, "image_id": None}
    if "requirements" in artifacts:
        result["requirements"] = [r["id"] for r in artifacts["requirements"]["requirements"]]
    if "spec" in artifacts:
        result["criteria"] = [{k: c[k] for k in ("id", "requirement_id", "check_ids")}
                              for c in artifacts["spec"]["criteria"]]
    if "preview" in artifacts:
        pinned = artifacts["preview"]
        result.update(commit=pinned["commit"], recipe_sha256=pinned["recipe_digest"],
                      definitions=_definitions(pinned["recipe"]), image_id=_image(pinned))
        checks = _run_checks(state)
        result["failed"] = sorted(i for i, c in checks.items() if not c["passed"])
        result["checks"] = {i: c["passed"] for i, c in checks.items()}
    return result


def _asset_evidence(repo: sources.Repository, repository: str, number: int) -> tuple[dict | None, str]:
    from .workflow import _validate_issue_asset

    try:
        raw = knowledge.read_committed_asset(repo, f".dark-factory/issues/issue-{number}.json")
        if raw is None:
            return None, "missing"
        asset = json.loads(raw)
        if knowledge._history_bytes(asset) != raw:
            return None, "damaged"
        _validate_issue_asset(asset)
    except _UNREADABLE:
        return None, "damaged"
    if asset["repository"] != repository or asset["issue_number"] != number:
        return None, "other_issue"
    provenance = asset.get("verification_provenance", {})
    checks = {c["id"]: c["passed"] for c in asset.get("verification", [])}
    through = "verify" if asset["through"] == "report" else asset["through"]
    return {"source": "committed_asset", "run_id": None, "through": through,
            "requirements": [r["id"] for r in asset["requirements"]], "criteria": asset.get("criteria", []),
            "checks": checks, "failed": sorted(i for i, passed in checks.items() if not passed),
            "commit": provenance.get("commit"), "recipe_sha256": provenance.get("recipe_digest"),
            "definitions": None, "image_id": None}, "read"


def _git_ok(repo: sources.Repository, *args: str) -> bool:
    result = sources.git_run(repo.root, *args, check=False)
    if result.returncode not in {0, 1}:
        raise ValueError("Git history could not be read")
    return result.returncode == 0


def _changed(repo: sources.Repository, old: str, new: str) -> set[bytes]:
    return set(sources.git_run(repo.root, "diff-tree", "-r", "-z", "--no-renames", "--name-only",
                               old, new).stdout.split(b"\0")) - {b""}


def _integration(repo: sources.Repository, target: str, child: dict, commit: str,
                 decisions: _Decisions) -> tuple[str, str]:
    """Return integrated, not_integrated or integration_unconfirmed, and the ground."""
    if sources.git_run(repo.root, "cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode:
        return "integration_unconfirmed", "commit_not_available"
    if _git_ok(repo, "merge-base", "--is-ancestor", commit, target):
        return "integrated", "ancestor"
    applied = child.get("applied_as")
    if applied is not None:
        # Another lineage never counts by itself. A person must have approved
        # a decision that names the issue, its verified commit and the result.
        known = not sources.git_run(repo.root, "cat-file", "-e", f"{applied}^{{commit}}", check=False).returncode
        if not known or not _git_ok(repo, "merge-base", "--is-ancestor", applied, target):
            return "integration_unconfirmed", "applied_commit_not_in_integration"
        if decisions.states(child.get("decision"), ("統合済み", "integrated"),
                            f"{child['repository']}#{child['issue_number']}", commit, applied):
            return "integrated", "approved_decision"
        return "integration_unconfirmed", "decision_missing"
    if sources.git_run(repo.root, "rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
        return "integration_unconfirmed", "history_incomplete"
    base = sources.git_run(repo.root, "merge-base", commit, target, check=False)
    fork = base.stdout.decode("ascii", "replace").strip()
    if base.returncode or not _OID.fullmatch(fork):
        return "integration_unconfirmed", "unrelated_history"
    # When no file of the child changed on the other side, it cannot have been
    # squashed or reapplied there. Otherwise only a person can tell.
    touched = _changed(repo, fork, commit)
    if touched and not touched & _changed(repo, fork, target):
        return "not_integrated", "files_unchanged_in_integration"
    return "integration_unconfirmed", "different_history"


def _verification(repo: sources.Repository, store: Store, target: str, raw: Any) -> dict:
    """Read one result set and keep only what is bound to the integration commit."""
    item = _object(raw, {"children"}, {"run_id", "receipt"})
    children = _strings(item["children"], 16)
    if ("run_id" in item) == ("receipt" in item):
        raise ValueError("Verification needs either a run or a receipt")
    result = {"children": children, "source": "local_run", "run_id": item.get("run_id"), "issue": None,
              "repository": None, "status": "read", "bound_as": None, "recipe_sha256": None,
              "definitions": None, "image_id": None, "results": {}, "last": {}, "unrecorded": 0}
    if "receipt" in item:
        result["source"] = "receipt"
        try:
            receipt = delivery.verify_receipt(item["receipt"])
        except _UNREADABLE:
            return dict(result, status="damaged")
        identity = receipt["identity"]
        result.update(run_id=identity["run_id"], repository=identity["repository"].casefold(),
                      image_id=identity.get("image_id"))
        if receipt["schema_version"] != delivery.RECEIPT_VERSION:
            return dict(result, status="unsupported_version")
        state, readable = _load_run(store, identity["run_id"])
        if readable != "unavailable":
            try:
                delivery.verify_receipt_against_run(
                    receipt, repo, store, scenario_sha256=identity["operator_scenario_sha256"])
                result["definitions"] = _definitions(_artifact(store, state["run_id"], "preview")["recipe"])
            except _UNREADABLE:
                return dict(result, status="differs_from_run")
        else:
            # Only the receipt's own digest was checked. The run is not here.
            result["status"] = "integrity_only"
        if identity["candidate_sha"] != target:
            return dict(result, status="other_commit")
        checks = {c["id"]: True for c in receipt["verification"]["checks"] if c["kind"] == "recipe"}
        return dict(result, bound_as="candidate", recipe_sha256=identity["recipe_sha256"], results=checks)
    state, readable = _load_run(store, item["run_id"])
    if state is None:
        return dict(result, status=readable)
    result["issue"] = _run_issue(state)
    result["repository"] = result["issue"].rsplit("#", 1)[0] if result["issue"] else None
    try:
        pinned = _artifact(store, state["run_id"], "preview")
        checks = _run_checks(state)
        result["definitions"] = pinned and _definitions(pinned["recipe"])
        result["image_id"] = pinned and _image(pinned)
    except _UNREADABLE:
        return dict(result, status="damaged")
    if pinned is None:
        return dict(result, status="not_verified")
    if pinned["commit"] == target:
        bound, values = "candidate", {i: c["passed"] for i, c in checks.items()}
    elif state["revision"] == target:
        # Verification can also run the checks on the base commit of a run.
        bound = "baseline"
        values = {i: c.get("baseline_passed") for i, c in checks.items()}
    else:
        return dict(result, status="other_commit" if checks else "not_verified")
    values = {i: v for i, v in values.items() if type(v) is bool}
    if _artifact(store, state["run_id"], "verify") is None:
        if _only_checks_failed(state):
            # The runner's results stand. Their failures keep the split incomplete.
            result["status"] = "checks_failed"
        else:
            # A failure counts from any finished run, a success only after approval.
            values = {i: v for i, v in values.items() if v is False}
            result["status"] = "not_approved" if checks else "not_verified"
    # A retry that passed does not clear the failure before it.
    earlier, result["unrecorded"] = _earlier_attempts(
        state, bool(checks), bound, any(c.get("baseline_mode") == "compare" for c in pinned["recipe"]["checks"]))
    return dict(result, bound_as=bound, recipe_sha256=pinned["recipe_digest"], last=values,
                results=values | dict.fromkeys(earlier, False))


def _local_failures(repo: sources.Repository, store: Store, target: str, given: set) -> tuple[list[dict], int, list[dict]]:
    """Find failures at the integration commit in local runs that the caller did not name."""
    try:
        names = sorted(p.name for p in store.runs_dir.iterdir() if re.fullmatch(r"[0-9a-f]{32}", p.name))
    except FileNotFoundError:
        return [], 0, []
    found, unreadable, partial = [], 0, []
    for name in names:
        if name in given:
            continue
        result = _verification(repo, store, target, {"children": [], "run_id": name})
        unreadable += result["status"] in {"damaged", "unavailable"}
        partial += [result] if result["unrecorded"] else []
        failures = {i: False for i, passed in result["results"].items() if not passed}
        if failures:
            found.append(dict(result, results=failures, last={}, omitted=True, used=set()))
    return found, unreadable, partial


def _same_check(evidence: dict, other: dict, check: str) -> str | None:
    """Return None when both sides run the same check, otherwise why not."""
    if evidence["recipe_sha256"] == other["recipe_sha256"]:
        return None
    if evidence["definitions"] is None or other["definitions"] is None:
        return "check_definition_unknown"
    return None if evidence["definitions"].get(check) == other["definitions"].get(check) else "check_definition_differs"


def _failures(check: str, definition: tuple[str, str] | None, other: dict) -> list[str]:
    """Return the failed checks of a run that ran the same command, under any name or settings.

    A success needs equal settings, but a failure of the command counts until
    it is explained. When the command is unknown, the same ID is taken for it.
    """
    return [i for i, passed in other["results"].items() if not passed and (
        i == check if definition is None else other["definitions"][i][1] == definition[1])]


def _result(verification: dict, check: str) -> tuple[str, str]:
    if not verification["results"][check]:
        return "failed", verification["bound_as"]
    if verification["status"] == "integrity_only":
        return "unconfirmed", "integrity_only"
    return "passed", verification["bound_as"]


def _strongest(found: list[tuple[str, str]]) -> tuple[str, str] | None:
    """A failure outweighs every success. A run outweighs a file that only claims one."""
    return min(found, key=lambda f: ("failed", "passed", "unconfirmed").index(f[0]), default=None)


def _in_image(child: dict, evidence: dict, other: dict, decisions: _Decisions,
              images: dict[str, dict]) -> tuple[str, str] | None:
    """Return None when both sides ran in the same image, otherwise how a success there counts.

    The command alone does not tell what ran, because an image can be rebuilt
    under the same tag. Where no image is recorded, the child's commit or the
    run stands for it, so that a decision covers that evidence and nothing else.
    """
    if evidence["image_id"] is not None and evidence["image_id"] == other["image_id"]:
        return None
    approved = decisions.states(child.get("image_confirmation"), ("イメージ更新", "image change"),
                                f"{child['repository']}#{child['issue_number']}",
                                evidence["image_id"] or evidence["commit"], other["image_id"] or other["run_id"])
    images[other["run_id"]] = {"run_id": other["run_id"], "child": evidence["image_id"],
                               "integration": other["image_id"], "approved": approved}
    if approved:
        return "passed", "image_change_approved"
    return "unconfirmed", "image_differs" if evidence["image_id"] and other["image_id"] else "image_unknown"


def _recheck(check: str, child: dict, evidence: dict, target: str, verifications: list[dict],
             decisions: _Decisions, images: dict[str, dict]) -> tuple[str, str]:
    """Return the result of one child check on the integration commit, and its ground."""
    found, reason = [], "no_result_for_integration"
    if evidence["commit"] == target:
        found.append(("passed", "verified_at_this_commit") if evidence["source"] == "local_run"
                     else ("unconfirmed", UNSIGNED[evidence["source"]]))
    known = evidence["definitions"] or next(
        (v["definitions"] for v in verifications
         if v["definitions"] and v["recipe_sha256"] == evidence["recipe_sha256"]), {})
    for other in verifications:
        failures = _failures(check, known.get(check), other)
        if failures:
            other["used"].update(failures)
            found.append(("failed", "local_run_not_named_in_query" if other["omitted"] else other["bound_as"]))
        if other["omitted"]:
            continue
        if child["id"] not in other["children"] or check not in other["results"]:
            continue
        if other["repository"] != child["repository"]:
            reason = "other_repository"
            continue
        difference = _same_check(evidence, other, check)
        if difference:
            reason = difference
            continue
        other["used"].add(check)
        result = _result(other, check)
        # A result without its run stays unconfirmed in any image.
        found.append((result[0] == "passed" and _in_image(child, evidence, other, decisions, images)) or result)
    return _strongest(found) or ("pending", reason)


def _child(repo: sources.Repository, store: Store, target: str, draft: dict, entry: dict | None,
           decisions: _Decisions, verifications: list[dict], own: list[dict]) -> dict:
    """Judge one draft, and add the checks of its criteria to ``own``. ``requirements`` holds a status for each of its own requirement IDs."""
    report: dict[str, Any] = {"id": draft["id"], "draft_sha256": _DIGEST(draft), "status": "unassigned",
                              "reason": None, "repository": None, "issue_number": None, "commit": None,
                              "through": None, "integration": None, "evidence": None, "requirements": []}
    if entry is None:
        return report
    report.update(repository=entry["repository"], issue_number=entry["issue_number"])
    if entry.get("draft_sha256") != report["draft_sha256"]:
        return dict(report, status="mapping_outdated", reason="draft_changed_or_not_recorded")
    asset, asset_state = _asset_evidence(repo, entry["repository"], entry["issue_number"])
    evidence, run_state = asset, "not_given"
    report["status"] = "evidence_missing"
    if "run_id" in entry:
        state, run_state = _load_run(store, entry["run_id"])
        if state is not None:
            if _run_issue(state) != f"{entry['repository']}#{entry['issue_number']}":
                evidence, run_state = None, "other_issue"
            else:
                try:
                    evidence = _run_evidence(store, state)
                except _UNREADABLE:
                    evidence, run_state = None, "damaged"
        elif run_state == "damaged":
            evidence = None
    # Say what could be read here. A new clone has no private run records.
    report["evidence"] = {"used": evidence and evidence["source"], "run": run_state, "asset": asset_state,
                          "recipe_sha256": evidence and evidence["recipe_sha256"]}
    if evidence is None:
        return dict(report, reason="no_usable_evidence")
    report.update(through=evidence["through"], commit=evidence["commit"])
    own.append({"child": draft["id"], "recipe_sha256": evidence["recipe_sha256"],
                "definitions": evidence["definitions"],
                "check_ids": {i for c in evidence["criteria"] for i in c["check_ids"]}})
    if evidence["failed"]:
        return dict(report, status="check_failed", reason="child_verification_failed",
                    failed_checks=evidence["failed"])
    if evidence["through"] != "verify":
        return dict(report, status="partially_approved", reason="verification_not_approved")
    if evidence["commit"] is None:
        return dict(report, reason="verified_commit_not_recorded")
    status, ground = _integration(repo, target, entry, evidence["commit"], decisions)
    report["integration"] = {"status": status, "ground": ground, "applied_as": entry.get("applied_as")}
    images: dict[str, dict] = {}
    for ident in evidence["requirements"]:
        criteria = []
        statuses = []
        for criterion in evidence["criteria"]:
            if criterion["requirement_id"] != ident:
                continue
            rows = []
            for check in criterion["check_ids"]:
                if evidence["checks"].get(check) is not True:
                    statuses.append("evidence_missing")
                    rows.append({"id": check, "child": "missing", "integration": "pending", "reason": None})
                    continue
                result, reason = _recheck(check, dict(entry, id=draft["id"]), evidence, target, verifications,
                                          decisions, images)
                rows.append({"id": check, "child": "passed", "integration": result, "reason": reason})
                statuses.append(_RESULT[result])
            if not rows:
                statuses.append("evidence_missing")
            criteria.append({"id": criterion["id"], "checks": rows})
        # Results at the integration commit say nothing about a child that is not in it.
        if status != "integrated":
            statuses = [s for s in statuses if s == "evidence_missing"] + [status]
        labels = {c["reason"] for item in criteria for c in item["checks"]
                  if c["integration"] == "unconfirmed" or c["reason"] == "image_change_approved"}
        if evidence["source"] != "local_run":
            labels.add(UNSIGNED[evidence["source"]])
        report["requirements"].append({"id": ident, "criteria": criteria, "evidence_labels": sorted(labels),
                                       "status": _worst(statuses) if criteria else "evidence_missing"})
    report["status"] = _worst(r["status"] for r in report["requirements"])
    report["reason"] = ground if status != "integrated" else None
    # Leave the images out when another result in the child's own image already settles every check.
    matters = any((c["reason"] or "").startswith("image_") for r in report["requirements"]
                  for item in r["criteria"] for c in item["checks"])
    report["image_differences"] = [images[i] for i in sorted(images)] if matters else []
    return report


def _mapping(raw: Any, drafts: dict) -> tuple[dict[str, dict], list[str]]:
    entries: dict[str, dict] = {}
    unknown, issues = [], set()
    for value in _items(raw):
        entry = dict(_object(value, {"id", "repository", "issue_number"},
                             {"draft_sha256", "run_id", "applied_as", "decision", "links", "image_confirmation"}))
        if (not isinstance(entry["id"], str) or not _DRAFT_ID.fullmatch(entry["id"])
                or not isinstance(entry["repository"], str)
                or not delivery._REPO_RE.fullmatch(entry["repository"])
                or type(entry["issue_number"]) is not int or not 1 <= entry["issue_number"] <= 2_147_483_647
                or ("applied_as" in entry and (not isinstance(entry["applied_as"], str)
                                               or not _OID.fullmatch(entry["applied_as"])))):
            raise ValueError("Invalid child mapping")
        entry["repository"] = entry["repository"].casefold()
        issue = (entry["repository"], entry["issue_number"])
        if entry["id"] in entries or entry["id"] in unknown or issue in issues:
            raise ValueError("Each draft needs its own issue")
        issues.add(issue)
        links = entry.get("links", {})
        if not isinstance(links, dict) or any(not _strings(ids) for ids in links.values()):
            raise ValueError("Invalid requirement links")
        if entry["id"] not in drafts:
            unknown.append(entry["id"])
            continue
        entries[entry["id"]] = entry
    return entries, sorted(unknown)


def _part(child: dict, entry: dict | None, requirement: str) -> str:
    """Judge a child for one original requirement, narrowed to the linked child IDs."""
    links = (entry or {}).get("links", {}).get(requirement)
    if links is None or not child["requirements"]:
        return child["status"]
    own = {r["id"]: r["status"] for r in child["requirements"]}
    return _worst(own.get(ident, "evidence_missing") for ident in links)


def _tags(labels: Any) -> str:
    return f" [{', '.join(sorted(labels))}]" if labels else ""


def _labels(child: dict, entry: dict | None, requirement: str) -> set[str]:
    links = (entry or {}).get("links", {}).get(requirement)
    return {label for r in child["requirements"] if links is None or r["id"] in links
            for label in r["evidence_labels"]}


def _names(covered_by: list[str], entries: dict[str, dict]) -> list[str] | None:
    """Name the issues that cover a requirement, or None while one is unknown."""
    if any(i not in entries for i in covered_by):
        return None
    return [f"{entries[i]['repository']}#{entries[i]['issue_number']}" for i in covered_by]


def _approved(decisions: _Decisions, ident: Any, words: tuple[str, ...], names: list[str] | None,
              *values: str) -> str | None:
    """Return None when one line of a decision states this and names every issue, otherwise why not."""
    if not decisions.states(ident, words, *values):
        return "decision_missing"
    if names is None or not decisions.states(ident, words, *values, *names):
        return "decision_does_not_name_children"
    return None


def _joint(value: dict, covering: set[str], entries: dict[str, dict], verifications: list[dict],
           definition: tuple[str, str] | None) -> dict:
    """Judge one declared joint check by the results that belong to the children it joins."""
    repositories = {entries[i]["repository"] for i in covering if i in entries}
    found, reason = [], "no_result_for_integration"
    for other in verifications:
        # Without a definition no result has the declared recipe, so the check is pending anyway.
        failures = _failures(value["id"], definition, other) if definition else []
        if failures:
            other["used"].update(failures)
            found.append(("failed", "local_run_not_named_in_query" if other["omitted"] else other["bound_as"]))
        if other["omitted"]:
            continue
        # The recipe digest identifies the check, because its name alone does not.
        if other["recipe_sha256"] != value["recipe_sha256"] or value["id"] not in other["results"]:
            continue
        if repositories != {other["repository"]}:
            reason = "other_repository"
        elif not covering <= set(other["children"]):
            reason = "not_attributed_to_children"
        else:
            other["used"].add(value["id"])
            found.append(_result(other, value["id"]))
    result, reason = _strongest(found) or ("pending", reason)
    return dict(value, integration=result, reason=reason)


def _review_failures(raw: Any, verifications: list[dict], decisions: _Decisions) -> list[dict]:
    """Take out the failures that an approved decision explains, and return them.

    The check still needs a success of its own, which the last attempt of the
    same run can give. A later success alone settles nothing, because repeating
    a check until it passes does not explain a failure.
    """
    reviewed = []
    for value in _items(raw, MAX_LOCAL_FAILURES):
        _object(value, {"run_id", "check_id", "confirmation"})
        if any(not isinstance(v, str) for v in value.values()):
            raise ValueError("Invalid failure confirmation")
        if not decisions.states(value["confirmation"], ("失敗の確認済み", "failure reviewed"),
                                value["run_id"], value["check_id"]):
            continue
        hits = [v for v in verifications
                if v["run_id"] == value["run_id"] and v["results"].get(value["check_id"]) is False]
        for verification in hits:
            del verification["results"][value["check_id"]]
            if verification["last"].get(value["check_id"]):
                verification["results"][value["check_id"]] = True
        if hits:
            reviewed.append(value)
    return reviewed


def run(repo: sources.Repository, payload: Any) -> dict:
    query = _object(payload, {"split", "integration_commit"}, {"children", "verifications", "joint_checks",
                                                                   "joint_checks_not_needed",
                                                                   "failure_confirmations"})
    target = knowledge._revision(repo, query["integration_commit"])
    coverage, drafts, split_sha256 = _split(query["split"])
    entries, unknown = _mapping(query.get("children", []), drafts)
    known = {r["id"] for r in coverage}
    for ident, entry in entries.items():
        if set(entry.get("links", {})) - set(drafts[ident].get("covers", [])):
            raise ValueError("A link names a requirement that the draft does not cover")
    store = Store(repo.state_dir)
    given = [dict(_verification(repo, store, target, v), used=set(), omitted=False)
             for v in _items(query.get("verifications", []))]
    omitted, unreadable, partial = _local_failures(
        repo, store, target, {v["run_id"] for v in given if v["source"] == "local_run"})
    verifications = given + omitted
    decisions = _Decisions(repo)
    reviewed = _review_failures(query.get("failure_confirmations", []), verifications, decisions)
    own: list[dict] = []
    children = {ident: _child(repo, store, target, draft, entries.get(ident), decisions, verifications, own)
                for ident, draft in drafts.items()}
    # Neither an asset nor a declaration says what a check runs. A recipe with the same digest does.
    recipes = {v["recipe_sha256"]: v["definitions"] for v in [*verifications, *own] if v["definitions"]}
    joint = []
    for value in _items(query.get("joint_checks", [])):
        _object(value, {"id", "recipe_sha256", "requirements"}, {"confirmation"})
        if (not isinstance(value["id"], str) or not delivery._CHECK_ID_RE.fullmatch(value["id"])
                or not isinstance(value["recipe_sha256"], str) or not _SHA.fullmatch(value["recipe_sha256"])
                or not _strings(value["requirements"]) or set(value["requirements"]) - known):
            raise ValueError("Invalid joint check")
        covering = {i for r in coverage if r["id"] in value["requirements"] for i in r["covered_by"]}
        definition = recipes.get(value["recipe_sha256"], {}).get(value["id"])
        # A child's own check says nothing about how the children work together, whatever its name.
        # When one side is unknown, the same ID is taken for the same check.
        owners = set()
        for child in own:
            known_here = child["definitions"] or recipes.get(child["recipe_sha256"], {})
            for check in child["check_ids"]:
                other = known_here.get(check)
                if (other[1] == definition[1]) if other and definition else (check == value["id"]):
                    owners.add(child["child"])
        joint.append(dict(_joint(value, covering, entries, verifications, definition), belongs_to=sorted(owners)))
    alone: dict[str, dict] = {}
    for value in _items(query.get("joint_checks_not_needed", [])):
        _object(value, {"requirement"}, {"reason", "confirmation"})
        ident = value["requirement"]
        if (not isinstance(ident, str) or ident not in known or ident in alone
                or not isinstance(value.get("reason", ""), str)):
            raise ValueError("Invalid joint check exemption")
        alone[ident] = value
    requirements, advice = [], []
    for item in coverage:
        row = {"id": item["id"], "kind": item["kind"], "text": item["text"]}
        if "excluded_reason" in item:
            confirmed = bool(item["excluded_reason"]) and decisions.states(
                item["confirmation"], ("対象外", "excluded"), item["id"])
            row.update(status="excluded" if confirmed else "exclusion_unconfirmed",
                       reason=item["excluded_reason"],
                       confirmation=item["confirmation"] if confirmed else None)
        elif not item["covered_by"]:
            row["status"] = "unassigned"
        else:
            parts = {i: _part(children[i], entries.get(i), item["id"]) for i in item["covered_by"]}
            names = _names(item["covered_by"], entries)
            checks = []
            for j in joint:
                if item["id"] not in j["requirements"]:
                    continue
                refusal = j["belongs_to"] and _approved(
                    decisions, j.get("confirmation"), ("結合検査", "joint check"), names,
                    item["id"], j["id"], j["recipe_sha256"])
                checks.append({k: j[k] for k in ("id", "integration", "reason", "belongs_to")}
                              | {"refused": refusal or None})
                if refusal and names:
                    advice.append(
                        f"{item['id']}: to use {j['id']} as the joint check all the same, name in confirmation of this "
                        "joint_checks entry an approved decision with the line \"joint check: "
                        f"{' '.join([item['id'], j['id'], j['recipe_sha256'], *names])}\".")
            labels = {c["reason"] for c in checks if c["integration"] == "unconfirmed"}
            labels = labels.union(*(_labels(children[i], entries.get(i), item["id"]) for i in parts))
            statuses = [*parts.values(), *(_RESULT[c["integration"]] for c in checks),
                        *("joint_check_missing" for c in checks if c["refused"])]
            if len(parts) > 1 and not checks:
                # The children's own checks say nothing about how they work together.
                value = alone.get(item["id"], {})
                refusal = "no_joint_check_declared" if not value else "reason_missing" if (
                    not value.get("reason", "").strip()) else _approved(
                    decisions, value.get("confirmation"), ("結合検査不要", "no joint check"), names, item["id"])
                row["not_covered_by_checks"] = {
                    "reason": refusal or "joint_check_not_needed", "explanation": value.get("reason"),
                    "confirmation": None if refusal else value["confirmation"]}
                if refusal and names:
                    advice.append(
                        f"{item['id']}: if no joint check is needed, add a joint_checks_not_needed entry with a reason, and "
                        "name in its confirmation an approved decision with the line \"no joint check: "
                        f"{' '.join([item['id'], *names])}\".")
                if refusal:
                    statuses.append("joint_check_missing")
            row.update(children=parts, joint_checks=checks, evidence_labels=sorted(labels), status=_worst(statuses))
        row["next_check"] = NEXT_CHECK[row["status"]]
        requirements.append(row)
    unexplained = [{"run_id": v["run_id"], "check_id": check} for v in given
                   for check, passed in sorted(v["results"].items()) if not passed and check not in v["used"]]
    local = [{"run_id": v["run_id"], "check_id": check, "bound_as": v["bound_as"], "same_check": check in v["used"]}
             for v in omitted for check in sorted(v["results"])]
    counted = sorted((v["run_id"], check) for v in verifications for check, passed in v["results"].items()
                     if not passed and (check in v["used"] or not v["omitted"]))
    # A failure of a check that this query uses comes first, and is never cut off.
    local.sort(key=lambda f: not f["same_check"])
    unrecorded = {v["run_id"]: v["unrecorded"] for v in [*given, *partial] if v["unrecorded"]}
    attempts = sum(unrecorded.values())
    counts = {name: sum(r["status"] == name for r in requirements) for name in ("met", "excluded")}
    counts["open"] = len(requirements) - counts["met"] - counts["excluded"]
    complete = (counts["met"] > 0 and not counts["open"] and not unknown and not unexplained
                and all(c["status"] == "met" for c in children.values()))
    summary = [f"{'complete' if complete else 'incomplete'} at {target}: {counts['met']} met, "
               f"{counts['excluded']} excluded, {counts['open']} open" + _tags(
                   {label for r in requirements for label in r.get("evidence_labels", [])})
               + (f" [{len(local)} unlisted local failure{'s' if len(local) > 1 else ''}]" if local else "")
               + (f" [{len(reviewed)} reviewed failure{'s' if len(reviewed) > 1 else ''}]" if reviewed else "")
               + (f" [{attempts} attempt{'s' if attempts > 1 else ''} without saved results]" if attempts else "")]
    for row in requirements:
        parts = ", ".join(f"{i}={s}" for i, s in row.get("children", {}).items())
        summary.append(f"{row['id']}: {row['status']}" + (f" ({parts})" if parts else "")
                       + _tags(row.get("evidence_labels", []))
                       + f". {row['next_check']}")
        for c in row.get("joint_checks", []):
            summary.append(f"{row['id']}: joint check {c['id']} " + (
                f"is refused ({c['refused']}). It is an own check of {', '.join(c['belongs_to'])}." if c["refused"]
                else f"is {'declared' if c['integration'] == 'pending' else 'accepted'} ({c['integration']}). This tool cannot judge what it covers."))
        missing = (row.get("not_covered_by_checks") or {}).get("reason")
        if missing in {"decision_missing", "decision_does_not_name_children", "reason_missing"}:
            summary.append(f"{row['id']}: the statement that no joint check is needed is refused ({missing}).")
        if (row.get("not_covered_by_checks") or {}).get("confirmation"):
            summary.append(f"{row['id']}: a person decided that no joint check is needed.")
    summary += advice
    summary += [f"{c['id']}: {c['status']}. {NEXT_CHECK[c['status']]}" for c in children.values()
                if c["status"] != "met"]
    for c in children.values():
        for image in c.get("image_differences", []):
            if image["approved"]:
                summary.append(f"{c['id']}: a person accepted run {image['run_id']}, although " + (
                    "its image is not the child's." if image["child"] and image["integration"]
                    else "it is not recorded that both used the same image."))
                continue
            summary.append(
                f"{c['id']}: " + (f"the child was verified in image {image['child']}" if image["child"]
                                  else "the child's evidence records no image")
                + (f", and run {image['run_id']} used {image['integration']}" if image["integration"]
                   else f", and run {image['run_id']} records no image") + ". The check may be another one. Run it again in the child's image, or name in image_confirmation an approved decision "
                f"with the line \"image change: {c['repository']}#{c['issue_number']} "
                f"{image['child'] or c['commit']} {image['integration'] or image['run_id']}\".")
    summary += [f"{ident}: this mapping has no draft in the current split. Review it." for ident in unknown]
    summary += [f"Check {u['check_id']} failed at this commit and belongs to no listed requirement."
                for u in unexplained]
    summary += [f"Check {f['check_id']} failed at this commit in local run {f['run_id']}, which the query does not "
                "name." + ("" if f["same_check"]
                           else " This query evaluates no check with that command, so it is only shown.")
                for f in local[:MAX_LOCAL_FAILURES]]
    summary += [f"If the failure of {check} in run {run_id} had another cause than the code, name in "
                "failure_confirmations an approved decision with the line "
                f"\"failure reviewed: {run_id} {check}\". The check still needs a success."
                for run_id, check in counted[:MAX_LOCAL_FAILURES]]
    summary += [f"Check {r['check_id']} failed in run {r['run_id']}. A person reviewed this failure "
                f"({r['confirmation']}), so it does not count." for r in reviewed]
    if len(local) > MAX_LOCAL_FAILURES:
        summary.append(f"{len(local) - MAX_LOCAL_FAILURES} more local failures are not shown.")
    if unrecorded:
        shown = sorted(unrecorded)[:MAX_EVIDENCE]
        summary.append(f"{attempts} other verification attempt{'s' if attempts > 1 else ''} at this commit did not save "
                       f"every check result. They may hold failures. Runs: {', '.join(shown)}"
                       + (f" and {len(unrecorded) - len(shown)} more." if len(unrecorded) > len(shown) else "."))
    if unreadable:
        summary.append(f"{unreadable} local runs could not be read. They may hold failures.")
    return {
        "status": "complete" if complete else "incomplete", "integration_commit": target,
        # Assets and decisions come from this commit, private runs from local state.
        "evidence_commit": repo.revision,
        "split_sha256": split_sha256,
        "counts": counts, "requirements": requirements, "children": list(children.values()),
        "reviewed_failures": reviewed, "unknown_children": unknown, "joint_checks": joint, "unexplained_failures": unexplained,
        # Failures that the caller did not mention. Those of a used check count against it.
        "local_failures": local[:MAX_LOCAL_FAILURES],
        "omitted_local_failures": max(0, len(local) - MAX_LOCAL_FAILURES), "unreadable_local_runs": unreadable,
        # Attempts before a retry, whose failures at this commit nobody can look up any more.
        "unrecorded_attempts": [{"run_id": i, "attempts": unrecorded[i]} for i in sorted(unrecorded)],
        "verifications": [{k: v[k] for k in ("children", "source", "run_id", "issue", "status", "bound_as",
                                             "recipe_sha256", "image_id")} for v in given],
        "summary": summary, "limits": LIMITS,
    }
