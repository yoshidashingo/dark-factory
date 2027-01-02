"""Bounded local queue dispatch through the ordinary Factory gates.

A claimed dispatch is never reclaimed by time. An interrupted owner leaves a
visible hold for an operator to inspect using the recorded Factory run.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path
import time
import uuid

from . import interventions, issue_intake as intake, storage
from .state import STAGES, AutoRepairStopped, StateError, Store


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _file_binding(path, repo_root):
    if path is None:
        return None
    p = Path(path).expanduser()
    if p.is_symlink():
        raise intake.IssueIntakeError("queue input must not be a symlink")
    p = p.resolve(strict=True)
    main_root = storage.other_main_worktree(repo_root)
    if not p.is_file() or p.is_relative_to(repo_root) or (main_root and p.is_relative_to(main_root)) or p.stat().st_size > 4 * 1024 * 1024:
        raise intake.IssueIntakeError("queue input must be a bounded file outside the repository")
    with p.open("rb") as source:
        raw = source.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise intake.IssueIntakeError("queue input exceeds its size limit")
    return {"path": str(p), "sha256": hashlib.sha256(raw).hexdigest()}


def _config(repo, through, recipe, fixture, depends_on, auto_repair=True, workspace=False,
            review_advisories=False):
    if through not in STAGES[STAGES.index("requirements"):]:
        raise intake.IssueIntakeError("queue target must be requirements or later")
    if STAGES.index(through) >= STAGES.index("preview") and recipe is None:
        raise intake.IssueIntakeError("queue target requires a recipe")
    deps = sorted({intake.normalize_issue_id(x) for x in depends_on})
    if len(deps) > intake.MAX_DEPENDENCIES:
        raise intake.IssueIntakeError("too many queue dependencies")
    config = {"version": 1, "repo": str(repo.root), "base": repo.revision,
              "through": through, "recipe": _file_binding(recipe, repo.root),
              "fixture": _file_binding(fixture, repo.root), "depends_on": deps}
    # Always saved. An entry from before this setting has none, and stays without repair.
    config["auto_repair"] = bool(auto_repair)
    # Saved only when chosen, so that other entries keep the same saved settings. The version
    # changes too: an earlier dispatcher would ignore the key and run without it, and it refuses
    # a version it does not know.
    if workspace:
        config["workspace"] = True
        config["version"] = 2
    if review_advisories:
        config["review_advisories"] = True
        config["version"] = 3
    return config


def add(repo, issue, *, through="requirements", recipe=None, fixture=None,
        depends_on=(), rerun=False, max_attempts=3, auto_repair=True, workspace=False,
        review_advisories=False):
    issue = intake.normalize_issue_id(issue)
    config = _config(repo, through, recipe, fixture, depends_on, auto_repair, workspace, review_advisories)
    if issue in config["depends_on"]:
        raise intake.IssueIntakeError("queue item cannot depend on itself")
    store = intake.IssueIntakeStore(repo.state_dir)
    return store.enqueue(intake.canonical_repo_key(repo), issue, repo.revision,
                         rerun=rerun, max_attempts=max_attempts,
                         _dispatch_config=_dump(config))


def _binding_matches(config, repo):
    version = 3 if config.get("review_advisories") is True else 2 if config.get("workspace") is True else 1
    if config.get("version") != version or config.get("base") != repo.revision:
        return False
    # Require the same checkout as well as the same committed revision.
    if config.get("repo") != str(repo.root):
        return False
    try:
        for key in ("recipe", "fixture"):
            item = config.get(key)
            if item is not None and _file_binding(item["path"], repo.root) != item:
                return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


class _OwnerLock:
    def __init__(self, directory, token):
        if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise intake.IssueIntakeError("invalid dispatch owner")
        self.path = directory / ("dispatch-" + token + ".lock")
        self.fd = None

    def acquire(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise intake.IssueIntakeError("invalid dispatch lock")
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return True

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _reap_interrupted(store, repo_key):
    # An exited dispatcher may have left a child running. Never requeue it.
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            store._schema(db)
            rows = db.execute(
                "SELECT q.queue_id,d.owner FROM intake_queue q JOIN intake_dispatch d "
                "ON q.queue_id=d.queue_id WHERE q.repo_key=? AND q.status='claimed'", (repo_key,)
            ).fetchall()
            for qid, owner in rows:
                lock = _OwnerLock(store.state_dir, owner)
                if lock.acquire():
                    try:
                        db.execute("UPDATE intake_queue SET status='held',updated_at_ms=? WHERE queue_id=?",
                                   (int(time.time() * 1000), qid))
                        db.execute("UPDATE intake_dispatch SET owner=NULL,reason='interrupted' WHERE queue_id=?", (qid,))
                    finally:
                        lock.close()
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _identity(state, issue, base):
    bound = state.get("issue")
    if not isinstance(bound, dict) or state.get("revision") != base:
        return False
    try:
        return intake.normalize_issue_id(f"{bound['repository']}#{bound['number']}") == issue
    except (KeyError, TypeError, ValueError):
        return False


def _completed(db, repo, repo_key, base, issue):
    # Require the verified report and an implementation integrated in the target.
    from . import sources
    rows = db.execute(
        "SELECT q.base_revision,d.run_id,d.config FROM intake_queue q JOIN intake_dispatch d "
        "ON q.queue_id=d.queue_id WHERE q.repo_key=? AND q.issue_id=? AND q.status='done' "
        "AND d.run_id IS NOT NULL ORDER BY q.seq DESC", (repo_key, issue)
    ).fetchall()
    for old_base, run_id, raw in rows:
        try:
            if json.loads(raw)["through"] != "report":
                continue
            store = Store(repo.state_dir)
            state = store.load(run_id)
            if not _identity(state, issue, old_base):
                continue
            store.get_artifact(run_id, "report")
            candidate = store.get_artifact(run_id, "preview").get("commit")
            if not isinstance(candidate, str) or not intake._GIT_QUEUE_OID.fullmatch(candidate):
                continue
            if sources.git_run(repo.root, "merge-base", "--is-ancestor", candidate, base,
                               check=False).returncode == 0:
                return True
        except (ValueError, OSError, sources.SourceError, RuntimeError, KeyError, TypeError):
            continue
    return False


def _dependency_cycle(db, repo, repo_key, base, issue):
    rows = db.execute(
        "SELECT q.issue_id,d.config,d.dependencies FROM intake_queue q JOIN intake_dispatch d "
        "ON q.queue_id=d.queue_id WHERE q.repo_key=? AND q.base_revision=? "
        "AND q.generation=(SELECT MAX(q2.generation) FROM intake_queue q2 "
        "JOIN intake_dispatch d2 ON d2.queue_id=q2.queue_id WHERE q2.repo_key=q.repo_key "
        "AND q2.base_revision=q.base_revision AND q2.issue_id=q.issue_id) "
        "AND (q.status IN ('queued','claimed') OR (q.status='held' AND d.reason='dependency_cycle')) LIMIT 1025", (repo_key, base)
    ).fetchall()
    if len(rows) > 1024:
        return "dependency_limit"
    graph = {}
    for node, raw, discovered in rows:
        graph.setdefault(node, set()).update(
            set(json.loads(raw)["depends_on"]) | set(json.loads(discovered)))
    if not _has_cycle(graph, issue):
        return None
    # A prerequisite that is already integrated does not block its dependent,
    # even when a new generation of it is waiting. Check only when needed.
    done = {dep: _completed(db, repo, repo_key, base, dep) for dep in set().union(*graph.values())}
    graph = {node: {dep for dep in deps if not done[dep]} for node, deps in graph.items()}
    return "dependency_cycle" if _has_cycle(graph, issue) else None


def _has_cycle(graph, issue):
    visiting, visited = set(), set()
    stack = [(issue, False)]
    while stack:
        node, leaving = stack.pop()
        if leaving:
            visiting.remove(node)
            visited.add(node)
        elif node in visiting:
            return True
        elif node not in visited:
            visiting.add(node)
            stack.append((node, True))
            stack.extend((dep, False) for dep in graph.get(node, ()))
    return False


def _claim(store, repo, repo_key, width, excluded):
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            store._schema(db)
            now = int(time.time() * 1000)
            db.execute(
                "UPDATE intake_queue SET status=CASE WHEN attempts<max_attempts THEN 'queued' ELSE 'failed' END,"
                "lease_token=NULL,lease_until_ms=NULL,updated_at_ms=? "
                "WHERE status='claimed' AND lease_until_ms<=? AND NOT EXISTS "
                "(SELECT 1 FROM intake_dispatch d WHERE d.queue_id=intake_queue.queue_id)", (now, now)
            )
            active = db.execute("SELECT COUNT(*) FROM intake_queue WHERE status='claimed'").fetchone()[0]
            if active >= width:
                db.commit()
                return None
            rows = db.execute(
                "SELECT q.queue_id,q.issue_id,q.base_revision,q.attempts,q.max_attempts,d.config,d.run_id,d.dependencies "
                "FROM intake_queue q JOIN intake_dispatch d ON d.queue_id=q.queue_id "
                "WHERE q.repo_key=? AND q.status='queued' ORDER BY q.attempts,q.seq", (repo_key,)
            ).fetchall()
            for qid, issue, base, attempts, maximum, raw, run_id, dependencies in rows:
                if qid in excluded:
                    continue
                config = json.loads(raw)
                own_deps = set(config["depends_on"]) | set(json.loads(dependencies))
                cycle = _dependency_cycle(db, repo, repo_key, base, issue) if own_deps else None
                if cycle:
                    db.execute("UPDATE intake_queue SET status='held' WHERE queue_id=?", (qid,))
                    db.execute("UPDATE intake_dispatch SET reason=? WHERE queue_id=?", (cycle, qid))
                    continue
                if any(not _completed(db, repo, repo_key, base, dep) for dep in own_deps):
                    db.execute("UPDATE intake_dispatch SET reason='dependency_wait' WHERE queue_id=?", (qid,))
                    continue
                if run_id is None and attempts >= maximum:
                    db.execute("UPDATE intake_queue SET status='failed' WHERE queue_id=?", (qid,))
                    db.execute("UPDATE intake_dispatch SET reason='attempt_limit' WHERE queue_id=?", (qid,))
                    continue
                token = uuid.uuid4().hex
                lock = _OwnerLock(store.state_dir, token)
                if not lock.acquire():
                    raise intake.IssueIntakeError("cannot acquire dispatch lock")
                now = int(time.time() * 1000)
                db.execute("UPDATE intake_queue SET status='claimed',attempts=?,updated_at_ms=?,"
                           "lease_token=NULL,lease_until_ms=NULL WHERE queue_id=?",
                           (attempts + (run_id is None), now, qid))
                db.execute("UPDATE intake_dispatch SET owner=?,reason='running' WHERE queue_id=?", (token, qid))
                db.commit()
                return {"queue_id": qid, "issue": issue, "config": config, "run_id": run_id, "owner": token, "lock": lock}
            db.commit()
            return None
        except BaseException:
            db.rollback()
            raise


def _update(store, item, status, reason, *, run_id=None, dependencies=None):
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            store._schema(db)
            row = db.execute("SELECT owner,run_id,config FROM intake_dispatch WHERE queue_id=?",
                             (item["queue_id"],)).fetchone()
            if row is None or row[0] != item["owner"]:
                raise intake.IssueIntakeError("dispatch ownership changed")
            if run_id is not None and row[1] not in (None, run_id):
                raise intake.IssueIntakeError("dispatch run binding changed")
            config = json.loads(row[2])
            if dependencies is not None:
                checked = sorted({intake.normalize_issue_id(x) for x in dependencies})
                db.execute("UPDATE intake_dispatch SET dependencies=? WHERE queue_id=?",
                           (_dump(checked), item["queue_id"]))
            db.execute("UPDATE intake_dispatch SET run_id=?,reason=?,owner=? WHERE queue_id=?",
                       (run_id or row[1], reason,
                        item["owner"] if status == "claimed" else None, item["queue_id"]))
            db.execute("UPDATE intake_queue SET status=?,updated_at_ms=? WHERE queue_id=?",
                       (status, int(time.time() * 1000), item["queue_id"]))
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _dependencies_ready(store, repo, repo_key, base, deps):
    with closing(store._connect()) as db:
        store._schema(db)
        return all(_completed(db, repo, repo_key, base, dep) for dep in deps)


def _stop_reason(repo, run_id, fallback):
    if not run_id:
        return fallback
    try:
        state = Store(repo.state_dir).load(run_id)
        if isinstance(state.get("clarification"), dict) and state["clarification"].get("status") != "answered":
            return "clarification_pending"
        for stage in STAGES:
            status = state["stages"][stage]["status"]
            if status == "blocked":
                return "stage_blocked"
            if status == "failed":
                return "stage_failed"
            if status == "running":
                return "stage_interrupted"
            if status == "passed" and Store.operator_approval_status(state, stage) in {"pending", "stale"}:
                return "approval_pending"
        if Store.risk_approval_status(state) in {"pending", "stale"}:
            return "approval_pending"
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return fallback


def _execute(repo, item, store, agent_runtime=None, agent_timeout=()):
    # Imports remain local to avoid a CLI import cycle.
    from . import cli
    from .preview import load_recipe
    from types import SimpleNamespace

    config = item["config"]
    if not _binding_matches(config, repo):
        _update(store, item, "failed", "binding_changed")
        return
    recipe = load_recipe(config["recipe"]["path"], repo.root) if config["recipe"] else None
    args = SimpleNamespace(allow_model_data=True, agent_timeout=agent_timeout, agent_runtime=agent_runtime)
    factory = cli._factory(args, repo, recipe, None)
    run_id = item["run_id"]
    if run_id is not None:
        from .agents import AgentRuntimeError, require_same_agent_runtime

        try:
            require_same_agent_runtime(agent_runtime, factory.store.load(run_id))
        except AgentRuntimeError:
            _update(store, item, "held", "agent_runtime_choice_required")
            return
    if run_id is None:
        run_id = factory.new_run(**{
            key: True for key in ("workspace", "review_advisories") if config.get(key) is True
        })
        _update(store, item, "claimed", "running", run_id=run_id)
        item["run_id"] = run_id
        factory.run_stage(run_id, "analyze")
        if factory.store.load(run_id)["stages"]["analyze"]["status"] != "passed":
            _update(store, item, "held", "analyze_stopped")
            return
        factory.bind_issue(run_id, item["issue"], config["fixture"]["path"] if config["fixture"] else None)
        if not _binding_matches(config, repo):
            _update(store, item, "held", "binding_changed")
            return
        factory.run_stage(run_id, "graph")
    state = factory.store.load(run_id)
    if not _identity(state, item["issue"], config["base"]) or state["stages"]["graph"]["status"] != "passed":
        _update(store, item, "held", "graph_stopped")
        return
    decision = cli._triage_bound_issue(factory, repo, run_id, args)
    if not cli._issue_triage_allows_work(decision):
        reason = "issue_hold" if decision.get("decision") == "hold" else "issue_gate_stopped"
        _update(store, item, "held", reason)
        return
    deps = sorted(set(config["depends_on"]) | {
        intake.normalize_issue_id(x) for x in decision.get("dependencies", [])})
    if item["issue"] in deps:
        _update(store, item, "failed", "dependency_cycle")
        return
    _update(store, item, "claimed", "running", dependencies=deps)
    if not _dependencies_ready(store, repo, intake.canonical_repo_key(repo), config["base"], deps):
        _update(store, item, "queued", "dependency_wait")
        return
    for stage in STAGES[STAGES.index("requirements"):STAGES.index(config["through"]) + 1]:
        state = factory.store.load(run_id)
        status = state["stages"][stage]["status"]
        if status == "passed":
            continue
        if status != "pending":
            _update(store, item, "held", _stop_reason(repo, run_id, "stage_stopped"))
            return
        previous = STAGES[STAGES.index(stage) - 1]
        if (Store.operator_approval_status(state, previous) not in {"not_required", "approved"}
            or (stage == "preview" and Store.risk_approval_status(state) not in {"not_required", "approved"})):
            _update(store, item, "held", "approval_pending")
            return
        opt_out = {} if config.get("auto_repair") is True else {"auto_repair": False}
        try:
            factory.run_stage(run_id, stage, **opt_out)
        except AutoRepairStopped as exc:
            _update(store, item, "held", "auto_repair_" + exc.code)
            return
        if factory.store.load(run_id)["stages"][stage]["status"] != "passed":
            _update(store, item, "held", _stop_reason(repo, run_id, "stage_stopped"))
            return
    factory.store.get_artifact(run_id, config["through"])
    state = factory.store.load(run_id)
    if Store.operator_approval_status(state, config["through"]) not in {"not_required", "approved"}:
        _update(store, item, "held", "approval_pending")
        return
    _update(store, item, "done", "target_passed")


def _handle_exception(store, item, repo):
    # Before a run ID is bound, no model stage can have started. Retry only
    # that boundary, bounded by the persisted attempt count and a new batch.
    with closing(store._connect()) as db:
        row = db.execute(
            "SELECT d.run_id,q.attempts,q.max_attempts FROM intake_dispatch d "
            "JOIN intake_queue q ON q.queue_id=d.queue_id WHERE d.queue_id=? AND d.owner=?",
            (item["queue_id"], item["owner"])).fetchone()
    if row is None:
        raise intake.IssueIntakeError("dispatch ownership changed")
    if row[0] is None:
        _update(store, item, "queued" if row[1] < row[2] else "failed",
                "pre_run_retry" if row[1] < row[2] else "attempt_limit")
    else:
        _update(store, item, "held", _stop_reason(repo, row[0], "execution_stopped"))


def run(repo, *, allow_model_data=False, batch=1, parallel_width=1, agent_runtime=None, agent_timeout=()):
    if allow_model_data is not True:
        raise intake.IssueIntakeError("queue run requires explicit model-data consent")
    from .agents import claude_effort, resolve_agent_runtime, resolve_codex_effort
    from .cli import _timeout_overrides
    from .runtime_profile import validate_timeout_overrides

    # Refuse an unknown runtime or effort, or a wrong timeout, before an entry is claimed.
    runtime = resolve_agent_runtime(agent_runtime)
    if runtime == "claude-code":
        claude_effort()
    elif runtime == "codex":
        resolve_codex_effort()
    validate_timeout_overrides(_timeout_overrides(agent_timeout))
    if type(batch) is not int or not 1 <= batch <= 64:
        raise intake.IssueIntakeError("queue batch must be from one through sixty-four")
    if type(parallel_width) is not int or not 1 <= parallel_width <= intake.MAX_QUEUE_WIDTH:
        raise intake.IssueIntakeError("queue width is invalid")
    store = intake.IssueIntakeStore(repo.state_dir)
    key = intake.canonical_repo_key(repo)
    _reap_interrupted(store, key)
    seen = set()
    for _ in range(batch):
        item = _claim(store, repo, key, parallel_width, seen)
        if item is None:
            break
        seen.add(item["queue_id"])
        try:
            from .sources import Repository
            current = Repository(repo.root)
            if intake.canonical_repo_key(current) != key:
                _update(store, item, "failed", "binding_changed")
                continue
            _execute(current, item, store, agent_runtime, agent_timeout)
        except Exception:
            # Never expose model output, subprocess stderr or exception text.
            # The run may still own a process. Do not automatically retry it.
            _handle_exception(store, item, repo)
        finally:
            item["lock"].close()
    return list_items(repo)



def reconcile(repo, queue_id):
    """Recognize a manually resumed run only after its saved target validates."""
    if not isinstance(queue_id, str) or len(queue_id) != 32 or any(c not in "0123456789abcdef" for c in queue_id):
        raise intake.IssueIntakeError("invalid queue ID")
    store = intake.IssueIntakeStore(repo.state_dir)
    key = intake.canonical_repo_key(repo)
    _reap_interrupted(store, key)
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            store._schema(db)
            row = db.execute(
                "SELECT q.issue_id,q.base_revision,q.status,d.run_id,d.config,d.owner,d.reason FROM intake_queue q "
                "JOIN intake_dispatch d ON q.queue_id=d.queue_id WHERE q.queue_id=? AND q.repo_key=?",
                (queue_id, key)).fetchone()
            if row is None or row[2] != "held" or not row[3] or row[5] is not None or row[6] == "abandoned":
                raise intake.IssueIntakeError("queue entry is not a held run")
            issue, base, _, run_id, raw, _, _ = row
            config = json.loads(raw)
            state_store = Store(repo.state_dir)
            state = state_store.load(run_id)
            if not _identity(state, issue, base) or config["repo"] != str(repo.root):
                raise intake.IssueIntakeError("saved run does not match queue binding")
            for field in ("recipe", "fixture"):
                bound = config.get(field)
                if bound is not None and _file_binding(bound["path"], repo.root) != bound:
                    raise intake.IssueIntakeError("queue input binding changed")
            issue_sha = state.get("issue_sha256")
            if issue_sha != intake.canonical_sha256(state["issue"]):
                raise intake.IssueIntakeError("saved issue binding is invalid")
            decision = store.latest_decision(run_id, issue_sha)
            from . import cli
            if not isinstance(decision, dict) or not cli._issue_triage_allows_work(decision) \
                    or store.has_unread_review(run_id, issue_sha):
                raise intake.IssueIntakeError("saved issue decision is not approved")
            snapshot = store.decision_input_snapshot(run_id, state["issue"])
            if not isinstance(snapshot, dict) or snapshot.get("intake_input_sha256") != decision.get("input_sha256"):
                raise intake.IssueIntakeError("saved issue decision changed")
            state_store.get_artifact(run_id, config["through"])
            for stage in STAGES[:STAGES.index(config["through"]) + 1]:
                if Store.operator_approval_status(state, stage) not in {"not_required", "approved"}:
                    raise intake.IssueIntakeError("saved run awaits operator approval")
            if STAGES.index(config["through"]) >= STAGES.index("preview") and Store.risk_approval_status(state) not in {"not_required", "approved"}:
                raise intake.IssueIntakeError("saved run awaits change-risk approval")
            from .preview import load_recipe
            from .workflow import _canonical_digest
            recipe = load_recipe(config["recipe"]["path"], repo.root) if config["recipe"] else None
            expected_digest = _canonical_digest(recipe) if recipe is not None else None
            if STAGES.index(config["through"]) >= STAGES.index("spec"):
                if state_store.get_artifact(run_id, "spec").get("recipe_digest") != expected_digest:
                    raise intake.IssueIntakeError("saved run recipe does not match queue binding")
            if config["fixture"]:
                from .sources import read_issue
                expected_issue = read_issue(repo, issue, config["fixture"]["path"])
                expected_issue["source_kind"] = "fixture"
                if state["issue"] != expected_issue:
                    raise intake.IssueIntakeError("saved issue does not match queue fixture")
            db.execute("UPDATE intake_queue SET status='done',updated_at_ms=? WHERE queue_id=?",
                       (int(time.time() * 1000), queue_id))
            db.execute("UPDATE intake_dispatch SET reason='target_passed' WHERE queue_id=?", (queue_id,))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return list_items(repo)


def abandon(repo, queue_id, confirm):
    """Give up a stopped run-bound entry after a person confirms that it stopped.

    The saved run is kept. Only this makes ``add(rerun=True)`` accept new inputs
    at the same base.
    """
    if not isinstance(queue_id, str) or len(queue_id) != 32 or any(c not in "0123456789abcdef" for c in queue_id):
        raise intake.IssueIntakeError("invalid queue ID")
    store = intake.IssueIntakeStore(repo.state_dir)
    key = intake.canonical_repo_key(repo)
    _reap_interrupted(store, key)

    def read(db):
        row = db.execute(
            "SELECT q.issue_id,q.base_revision,q.status,d.run_id,d.reason,d.owner FROM intake_queue q "
            "JOIN intake_dispatch d ON q.queue_id=d.queue_id WHERE q.queue_id=? AND q.repo_key=?",
            (queue_id, key)).fetchone()
        if (row is None or row[2] not in {"held", "failed"} or not row[3]
                or row[4] == "abandoned" or row[5] is not None):
            raise intake.IssueIntakeError("queue entry is not a stopped run")
        return row

    last_state = None

    def stages(run_id):
        """Describe the saved run. A stage with a live lease is executing now."""
        nonlocal last_state
        try:
            last_state = Store(repo.state_dir).load(run_id)
            saved = last_state["stages"]
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            return "saved state could not be read"
        for name, record in saved.items():
            lease = record.get("active_lease")
            if lease is not None and lease["expires_at_ms"] > time.time() * 1000:
                raise intake.IssueIntakeError(f"stage {name} of this run is executing; stop it first")
        return ", ".join(f"{name} {record['status']}" + (
            f" (process {record['active_lease']['owner_pid']}, lease expired)" if "active_lease" in record else "")
            for name, record in saved.items() if record["status"] != "pending") or "none started"

    with closing(store._connect()) as db:
        store._schema(db)
        seen = read(db)
    progress = stages(seen[3])
    confirm(f"abandon queue entry {queue_id}",
            f"issue: {seen[0]}\nbase: {seen[1]}\nrun: {seen[3]}\nreason: {seen[4]}\nstages: {progress}\n"
            "Confirm only if you inspected this run and none of its processes is still running.")
    try:
        # No stage may start between the last look at the run and the update.
        with Store(repo.state_dir).hold_stage_admission(seen[3]), closing(store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if read(db) != seen or stages(seen[3]) != progress:
                    raise intake.IssueIntakeError("queue entry changed during confirmation")
                db.execute("UPDATE intake_queue SET status='held',updated_at_ms=? WHERE queue_id=?",
                           (int(time.time() * 1000), queue_id))
                db.execute("UPDATE intake_dispatch SET reason='abandoned' WHERE queue_id=?", (queue_id,))
                db.commit()
            except BaseException:
                db.rollback()
                raise
    except StateError as exc:
        raise intake.IssueIntakeError("a stage of this run is starting; stop it first") from exc
    if last_state is not None:
        # Without a record, the abandoned entry stays visible as unmeasured.
        interventions.note(Store(repo.state_dir), last_state, "queue_abandon", {"queue_id": queue_id})
    return list_items(repo)


def list_items(repo):
    store = intake.IssueIntakeStore(repo.state_dir)
    key = intake.canonical_repo_key(repo)
    with closing(store._connect()) as db:
        store._schema(db)
        rows = db.execute(
            "SELECT q.queue_id,q.issue_id,q.base_revision,q.status,q.attempts,q.max_attempts,d.run_id,d.reason "
            "FROM intake_queue q JOIN intake_dispatch d ON d.queue_id=q.queue_id "
            "WHERE q.repo_key=? ORDER BY q.seq", (key,)).fetchall()
    return [dict(zip(("queue_id", "issue", "base_revision", "status", "attempts",
                      "max_attempts", "run_id", "reason"), row),
                 next_step=("Wait for the active dispatcher." if row[3] == "claimed" else
                            "Resolve the dependency cycle and enqueue with a new base or corrected scope."
                            if row[7] in {"dependency_cycle", "dependency_limit"} else
                            "Add the replacement with queue add --rerun."
                            if row[7] == "abandoned" else
                            "Inspect the saved run, use queue abandon after confirming it stopped, "
                            "then queue add --rerun with the intended inputs."
                            if row[7] == "binding_changed" and row[6] else
                            "Enqueue a new entry against the intended inputs."
                            if row[7] in {"binding_changed", "attempt_limit"} else
                            "Read factory review-notes and revisit the premise, then use normal gates and "
                            "queue reconcile."
                            if row[3] == "held" and row[6] and str(row[7]).startswith("auto_repair_") else
                            "Inspect the saved run, use normal Factory gates, then queue reconcile."
                            if row[3] in {"failed", "held"} and row[6] else
                            "Inspect the queue binding before adding a new entry."
                            if row[3] in {"failed", "held"} else
                            "Integrate the prerequisite and enqueue against the new base if needed." if row[7] == "dependency_wait" else
                            "Run the queue with explicit consent." if row[3] == "queued" else
                            "No action required.")) for row in rows]
