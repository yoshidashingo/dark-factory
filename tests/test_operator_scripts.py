import importlib.util
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents
from factory.sources import Repository
from factory.state import Store


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"_factory_{name}", SCRIPTS / f"factory_{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root, *args):
    import subprocess

    return subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    ).stdout.decode("utf-8", "replace").strip()


def _repository(root):
    root.mkdir()
    _git(root, "init", "--initial-branch=main")
    _git(root, "config", "user.email", "operator-tools@example.invalid")
    _git(root, "config", "user.name", "Operator Tools Tests")
    (root / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "fixture")
    return Repository(root)


class RecipeCheckScriptTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("recipe_check")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.repo = _repository(self.root)
        self.recipe_path = Path(self.temporary.name) / "recipe.json"

    @staticmethod
    def recipe(checks=None):
        return {
            "version": 1,
            "image": "python:3.11-slim",
            "argv": ["python3", "-I", "-m", "http.server", "8000", "--bind", "0.0.0.0", "--directory", "/workspace"],
            "port": 8000,
            "health_path": "/README.md",
            "checks": checks if checks is not None else [
                {"id": "syntax", "category": "static", "description": "Parse source.", "argv": ["python3", "-c", "pass"]},
                {"id": "acceptance", "category": "acceptance", "description": "Check CLI.", "argv": ["python3", "-c", "pass"]},
                {"id": "boundary", "category": "red_team", "description": "Check safe boundary.", "argv": ["python3", "-c", "pass"]},
            ],
        }

    def check(self, value):
        self.recipe_path.write_text(json.dumps(value), encoding="utf-8")
        return self.module.check_recipe(self.repo.root, self.recipe_path)

    def test_accepts_complete_recipe_without_running_docker(self):
        with patch("factory.preview.PreviewDeployment") as deployment:
            result, code = self.check(self.recipe())
        self.assertEqual(code, 0)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["candidate_check_id"], "recipe-check")
        self.assertEqual(result["check_ids"], ["syntax", "acceptance", "boundary"])
        deployment.assert_not_called()

    def test_missing_category_duplicate_id_and_inside_repo_recipe_are_rejected(self):
        missing = self.recipe(checks=self.recipe()["checks"][:2])
        result, code = self.check(missing)
        self.assertEqual(code, 1)
        self.assertEqual(result["missing_categories"], ["red_team"])

        duplicate_checks = self.recipe()["checks"]
        duplicate_checks[1]["id"] = "syntax"
        result, code = self.check(self.recipe(checks=duplicate_checks))
        self.assertEqual(code, 1)
        self.assertEqual(result["duplicate_check_ids"], ["syntax"])

        inside = self.root / "recipe.json"
        inside.write_text(json.dumps(self.recipe()), encoding="utf-8")
        result, code = self.module.check_recipe(self.repo.root, inside)
        self.assertEqual(code, 1)
        self.assertEqual(result["errors"], ["invalid_path_or_recipe_location"])

    def test_recipe_nested_too_deeply_is_invalid_json(self):
        self.recipe_path.write_text("[" * 30_000 + "]" * 30_000, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "factory_recipe_check.py"),
             "--repo", str(self.repo.root), "--recipe", str(self.recipe_path)],
            capture_output=True, text=True,
        )
        self.assertEqual((done.returncode, done.stderr), (1, ""))
        result = json.loads(done.stdout)
        self.assertFalse(result["accepted"])
        # CPython 3.14 parses this depth, so the recipe is rejected for what it lacks instead.
        self.assertTrue({"invalid_recipe_json", "missing_required_categories"} & set(result["errors"]), result)

    def test_cli_preview_example_is_valid_and_has_three_distinct_categories(self):
        example = ROOT / "examples" / "cli-preview-recipe.json"
        result, code = self.module.check_recipe(self.repo.root, example)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["check_ids"], ["python-syntax", "cli-response", "snapshot-boundary"])

    def test_invalid_recipe_shows_only_field_and_fixed_reason(self):
        for change, message in (
            ({"timeout_seconds": 180}, "checks[0].timeout_seconds must be between 1 and 120.0."),
            ({"MARKER": "MARKER"}, "checks[0] has missing or unexpected keys."),
            ({"argv": ["x", "MARKER\nMARKER"]}, "checks[0].argv[1] must not contain control characters."),
        ):
            with self.subTest(message=message), patch("factory.branch.check_snapshot_capacity") as capacity:
                recipe = self.recipe()
                recipe["checks"][0].update(change)
                result, code = self.check(recipe)
                self.assertEqual((code, result["accepted"], result["errors"]), (1, False, ["invalid_recipe"]))
                self.assertEqual(result["recipe_error"], message)
                self.assertNotIn("MARKER", json.dumps(result))
                capacity.assert_not_called()

    def test_snapshot_capacity_uses_committed_paths_including_identical_blobs(self):
        def git(*args, data):
            return subprocess.check_output(["git", "-C", str(self.root), *args], input=data).strip()

        full = git("hash-object", "-w", "--stdin", data=b"x" * 1_048_576)
        empty = git("hash-object", "-w", "--stdin", data=b"")
        one = git("hash-object", "-w", "--stdin", data=b"x")
        (self.root / "untracked").write_bytes(b"ignored")
        for extra, count, total in (([], 2000, 16_777_216), ([empty], 2001, 16_777_216),
                                    ([one], 17, 16_777_217)):
            with self.subTest(count=count):
                blobs = [full] * 16 + [empty] * (count - 16 - len(extra)) + extra
                records = [b"100644 " + oid + f"\titem-{i:04d}\0".encode() for i, oid in enumerate(blobs)]
                _git(self.root, "read-tree", "--empty")
                git("update-index", "-z", "--index-info", data=b"".join(records))
                _git(self.root, "commit", "-m", "capacity")
                head = _git(self.root, "rev-parse", "HEAD")
                result, code = self.check(self.recipe())
                self.assertEqual(result["revision"], head)
                self.assertEqual(result["snapshot_capacity"], {
                    "total_bytes": total, "limit_bytes": 16_777_216, "total_files": count, "limit_files": 2000,
                })
                self.assertEqual((code, result["accepted"], result["errors"]),
                                 (1, False, ["snapshot_capacity_exceeded"]) if extra else (0, True, []))
                self.assertFalse(self.repo.state_dir.exists())

    def test_other_preview_errors_do_not_expose_exception_text(self):
        from factory.preview import PreviewError

        with patch("factory.preview.load_recipe", side_effect=PreviewError("MARKER")):
            result, code = self.check(self.recipe())
        self.assertEqual((code, result["errors"]), (1, ["invalid_recipe"]))
        self.assertNotIn("recipe_error", result)
        self.assertNotIn("MARKER", json.dumps(result))

    def test_recipe_cli_rejects_non_regular_committed_entries_without_paths(self):
        oid = _git(self.root, "rev-parse", "HEAD:README.md")
        _git(self.root, "update-index", "--add", "--cacheinfo", f"120000,{oid},MARKER")
        _git(self.root, "commit", "-m", "link")
        self.recipe_path.write_text(json.dumps(self.recipe()), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "factory_recipe_check.py"),
             "--repo", str(self.repo.root), "--recipe", str(self.recipe_path)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertEqual(json.loads(result.stdout)["errors"], ["snapshot_capacity_unavailable"])
        self.assertNotIn("MARKER", result.stdout)

    def test_unavailable_snapshot_is_not_reported_as_over_capacity(self):
        from factory.branch import BranchError

        with patch("factory.branch.check_snapshot_capacity", side_effect=BranchError("MARKER")):
            result, code = self.check(self.recipe())
        self.assertEqual((code, result["accepted"], result["errors"]),
                         (1, False, ["snapshot_capacity_unavailable"]))
        self.assertNotIn("MARKER", json.dumps(result))
        self.assertNotIn("snapshot_capacity", result)


class IssueTriageScriptTests(unittest.TestCase):
    def test_fixture_cli_emits_reviewed_candidate_without_repository_writes(self):
        module = load_script("issue_triage")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = _repository(root / "repo")
            fixture = root / "issue.json"
            fixture.write_text(
                json.dumps(
                    {
                        "number": 31,
                        "title": "Synthetic CLI triage fixture",
                        "body": "Bounded fixture acceptance text.",
                        "state": "OPEN",
                        "url": "https://github.com/example/repo/issues/31",
                    }
                ),
                encoding="utf-8",
            )
            class FixtureAgents:
                def __init__(self, allow_model_data):
                    if allow_model_data is not True:
                        raise AssertionError("the CLI must pass its explicit local opt-in")
                    self.calls = []

                def respond(self, stage, role, instructions, data, schema):
                    self.calls.append((stage, role, data))
                    if role == "worker":
                        return (
                            {
                                "decision": "adopt",
                                "rationale": "The synthetic acceptance text is actionable.",
                                "reasons": ["bounded fixture evidence"],
                                "dependencies": [],
                                "estimate_minutes": 30,
                                "reconsideration": "Revisit if the synthetic scope changes.",
                            },
                            {"session_id": "fixture-worker"},
                        )
                    return (
                        {
                            "verdict": "PASS",
                            "decision": "adopt",
                            "rationale": "The decision follows the fixture text.",
                        },
                        {"session_id": "fixture-reviewer"},
                    )

            fixture_agents = FixtureAgents(True)
            stdout = io.StringIO()
            before_head = _git(repo.root, "rev-parse", "HEAD")
            before_status = _git(repo.root, "status", "--porcelain")
            with (
                patch.dict(os.environ, {"DARK_FACTORY_AGENT_RUNTIME": ""}),
                patch.object(agents, "CodexAgents", return_value=fixture_agents) as constructor,
                contextlib.redirect_stdout(stdout),
            ):
                code = module.main(
                    [
                        "triage",
                        "--repo",
                        str(repo.root),
                        "--issue",
                        "example/repo#31",
                        "--issue-fixture",
                        str(fixture),
                        "--allow-model-data",
                    ]
                )
            result = json.loads(stdout.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(result["candidate_check_id"], "triage-pilot")
            self.assertEqual((result["decision"], result["status"]), ("adopt", "reviewed"))
            self.assertEqual([call[1] for call in fixture_agents.calls], ["worker", "reviewer"])
            self.assertEqual(fixture_agents.calls[0][2]["issue"]["number"], 31)
            constructor.assert_called_once_with(True, timeout_overrides=None)
            self.assertEqual(_git(repo.root, "rev-parse", "HEAD"), before_head)
            self.assertEqual(_git(repo.root, "status", "--porcelain"), before_status)
            self.assertFalse(repo.state_dir.exists())


class DoctorScriptTests(unittest.TestCase):
    def setUp(self):
        self.module = load_script("doctor")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_empty_path_reports_missing_tools_without_attempting_network_or_model(self):
        report = self.module.diagnose(
            path=str(self.root / "empty"),
            env={"PATH": str(self.root / "empty"), "HOME": str(self.root)},
            cwd=self.root,
            runner=lambda *_args, **_kwargs: self.fail("missing tools must not be invoked"),
        )
        self.assertEqual(report["candidate_check_id"], "doctor")
        self.assertEqual(report["checks"]["git"]["status"], "missing")
        self.assertEqual(report["checks"]["gh"]["status"], "missing")
        self.assertEqual(report["checks"]["codex"]["status"], "missing")
        self.assertEqual(report["checks"]["claude_code"]["status"], "missing")
        self.assertEqual(report["checks"]["docker"]["status"], "missing")

    def test_git_version_accepts_one_build_label_and_reports_only_the_version(self):
        git = self.root / "git"
        git.touch(mode=0o700)
        for line, code, version in (
            ("git version 2.54.0 (Apple Git-157)", 0, "2.54.0"),
            ("git version 2.54.0", 0, "2.54.0"),
            ("git version 2.50.1.windows.1", 0, "2.50.1.windows.1"),
            ("git version 2.54.0 ()", 0, None),
            ("git version 2.54.0 ( )", 0, None),
            ("git version 2.54.0 (Apple (Git-157))", 0, None),
            ("git version 2.54.0 (Apple) (Git-157)", 0, None),
            ("git version 2.54.0 (Apple Git-157", 0, None),
            ("git version 2.54.0 (Apple Git-157) unexpected", 0, None),
            ("git version 2.54.0 (Apple Git-157); echo private", 0, None),
            ("git version " + "1" * 65, 0, None),
            ("git version 2.54.0 (" + "a" * 110 + ")", 0, None),
            ("git version 2.54.0 (Apple Git-157)", 1, None),
        ):
            with self.subTest(line=line, code=code):
                def runner(argv, **_kwargs):
                    self.assertEqual(argv, [str(git), "--version"])
                    return code, (line + "\n").encode()

                report = self.module.diagnose(
                    path=str(self.root), env={"HOME": str(self.root)}, cwd=self.root, runner=runner,
                )
                expected = {"status": "unsupported"} if version is None else {
                    "status": "available", "version": version,
                }
                self.assertEqual(report["checks"]["git"], expected)

    def test_one_available_model_runtime_is_enough(self):
        for codex, claude, expected in (
            ("available", "missing", 0), ("missing", "available", 0), ("missing", "unsupported", 1),
        ):
            checks = {name: {"status": "available"} for name in ("python", "git", "gh", "docker")}
            checks.update({"codex": {"status": codex}, "claude_code": {"status": claude}})
            with self.subTest(codex=codex, claude=claude), patch.object(
                self.module, "diagnose", return_value={"checks": checks}
            ), patch.dict(os.environ, {"DARK_FACTORY_AGENT_RUNTIME": ""}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.module.main([]), expected)
                for chosen, status in (("codex", codex), ("claude-code", claude), ("other", "missing")):
                    with patch.dict(os.environ, {"DARK_FACTORY_AGENT_RUNTIME": chosen}):
                        self.assertEqual(self.module.main([]), 0 if status == "available" else 1)
                checks["docker"]["status"] = "missing"
                self.assertEqual(self.module.main([]), 1)

    def test_valid_local_probes_are_deterministic_and_docker_uses_only_local_unix_socket(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name in ("git", "gh", "codex", "docker"):
            executable = bin_dir / name
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)
        home = self.root / "home"
        home.mkdir()
        socket_path = self.root / "docker.sock"
        local_socket = socket.socket(socket.AF_UNIX)
        self.addCleanup(local_socket.close)
        local_socket.bind(str(socket_path))
        context_document = [{
            "Name": "default",
            "Endpoints": {"docker": {"Host": "unix://" + str(socket_path)}},
        }]
        commands = []

        def runner(argv, **_kwargs):
            commands.append(argv)
            name = Path(argv[0]).name
            rest = argv[1:]
            if rest == ["--version"] and name == "git":
                return 0, b"git version 2.50.1\n"
            if rest == ["--version"] and name == "gh":
                return 0, b"gh version 2.82.1 (2026-01-01)\n"
            if rest == ["--version"] and name == "docker":
                return 0, b"Docker version 27.1.0, build fixture\n"
            if rest == ["context", "show"]:
                return 0, b"default\n"
            if rest == ["context", "inspect", "default"]:
                return 0, json.dumps(context_document).encode("utf-8")
            if rest[:3] == ["--context", "default", "info"]:
                return 0, b"27.1.0\n"
            self.fail(f"Unexpected diagnostic command: {rest!r}")

        with patch.object(
            agents,
            "_probe_codex_runtime",
            return_value={"version": "0.162.1", "version_source": "codex --version"},
        ):
            report = self.module.diagnose(
                path=str(bin_dir),
                env={"PATH": str(bin_dir), "HOME": str(home)},
                cwd=self.root,
                runner=runner,
            )
            repeated_report = self.module.diagnose(
                path=str(bin_dir),
                env={"PATH": str(bin_dir), "HOME": str(home)},
                cwd=self.root,
                runner=runner,
            )
        self.assertEqual(
            report["checks"]["python"],
            {
                "status": "available" if self.module.sys.version_info >= (3, 11) else "unsupported",
                "version": ".".join(map(str, self.module.sys.version_info[:3])),
            },
        )
        self.assertEqual(report["checks"]["git"], {"status": "available", "version": "2.50.1"})
        self.assertEqual(report["checks"]["gh"], {"status": "available", "version": "2.82.1"})
        self.assertEqual(report["checks"]["codex"]["version"], "0.162.1")
        self.assertEqual(report["checks"]["docker"]["status"], "available")
        self.assertEqual(report["checks"]["docker"]["context_kind"], "local_unix")
        self.assertEqual(repeated_report, report)
        self.assertTrue(any("info" in command for command in commands))

    def test_remote_docker_host_is_classified_without_a_daemon_probe(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        docker.chmod(0o700)
        commands = []

        def runner(argv, **_kwargs):
            commands.append(argv)
            return 0, b"Docker version 27.1.0, build fixture\n"

        result = self.module._docker_check(
            path=str(bin_dir),
            env={"PATH": str(bin_dir), "HOME": str(self.root), "DOCKER_HOST": "tcp://127.0.0.1:2375"},
            cwd=self.root,
            runner=runner,
        )
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["daemon_status"], "remote_not_probed")
        self.assertFalse(any("info" in command for command in commands))

    def test_local_endpoint_rejects_query_and_fragment_suffixes(self):
        self.assertEqual(
            self.module._local_endpoint("unix:///var/run/docker.sock"),
            ("local_unix", "/var/run/docker.sock"),
        )
        self.assertIsNone(self.module._local_endpoint("unix:///var/run/docker.sock?probe=remote"))
        self.assertIsNone(self.module._local_endpoint("unix:///var/run/docker.sock#remote"))


class RunIndexScriptTests(unittest.TestCase):
    def test_index_sorts_filters_and_skips_malformed_or_foreign_run_paths(self):
        module = load_script("run_index")
        with tempfile.TemporaryDirectory() as temporary:
            repo = _repository(Path(temporary) / "repo")
            store = Store(repo.state_dir)
            first = store.create(repo.revision)
            second = store.create(repo.revision)
            store.bind_issue(
                second,
                {
                    "number": 9,
                    "title": "private issue title",
                    "body": "private issue body marker",
                    "url": "https://github.com/example/repo/issues/9",
                    "state": "OPEN",
                },
            )

            artifact = {"stage": "analyze", "summary": "fixture"}
            review = {
                "verdict": "PASS",
                "session_id": "reviewer",
                "evidence": ["fixture"],
                "checks": [],
                "request_settings": {"model": "fixture", "effort": "standard"},
            }
            store.run_stage(second, "analyze", lambda _state: artifact, lambda _artifact, _state: review)
            malformed = store.runs_dir / ("d" * 32)
            malformed.mkdir()
            foreign = store.runs_dir / ("e" * 32)
            foreign.symlink_to(store.run_dir(first), target_is_directory=True)
            (store.runs_dir / "not-a-run").mkdir()

            results, truncated = module.list_runs(repo.state_dir)
            self.assertFalse(truncated)
            by_id = {item["run_id"]: item for item in results}
            self.assertEqual(set(by_id), {first, second})
            self.assertEqual(by_id[first]["stage"], "analyze")
            self.assertEqual(by_id[first]["verdict"], "WAIT")
            self.assertEqual(by_id[second]["stage"], "graph")
            self.assertEqual(by_id[second]["issue_number"], 9)
            self.assertEqual(module.list_runs(repo.state_dir, issue=9)[0], [by_id[second]])
            self.assertEqual(module.list_runs(repo.state_dir, stage="graph", verdict="WAIT")[0], [by_id[second]])
            serialized = json.dumps(results)
            self.assertNotIn("private issue", serialized)
            self.assertNotIn("body marker", serialized)


class RunMetricsScriptTests(unittest.TestCase):
    def test_current_and_legacy_status_fixtures_are_bounded_local_metrics(self):
        module = load_script("run_metrics")
        current = {
            "run_id": "a" * 32,
            "status": {
                "run_id": "a" * 32,
                "stages": {
                    "analyze": {
                        "status": "passed",
                        "attempts": 1,
                        "history": [{"attempt": 1, "status": "passed"}],
                    },
                    "requirements": {
                        "status": "failed",
                        "attempts": 1,
                        "history": [
                            {"attempt": 1, "status": "failed", "failure_class": "model_timeout"}
                        ],
                    },
                    "implement": {
                        "status": "blocked",
                        "attempts": 1,
                        "history": [{"attempt": 1, "status": "blocked"}],
                    },
                },
                "stop_gate": {"stage": "requirements", "status": "failed", "reason": "raw failure text"},
            },
        }
        report = module.summarize_status(current)
        self.assertEqual(report["candidate_check_id"], "run-metrics")
        self.assertEqual(report["metric_scope"], "local_candidate_run")
        self.assertFalse(report["production_dora_metrics"])
        stages = {item["stage"]: item for item in report["stages"]}
        self.assertEqual(stages["analyze"]["attempts"], 1)
        self.assertEqual(stages["analyze"]["successes"], 1)
        self.assertEqual(stages["requirements"]["waiting_classifications"], ["transient_model_timeout"])
        self.assertIn("review_blocked", stages["implement"]["waiting_classifications"])
        self.assertNotIn("raw failure text", json.dumps(report))

        legacy = {
            "run_id": "b" * 32,
            "stages": {
                "analyze": {"status": "passed", "attempts": 2},
                "requirements": {"status": "pending", "attempts": 0},
            },
            "stop_gate": {
                "stage": "requirements",
                "status": "pending",
                "reason": "issue is not bound",
            },
        }
        legacy_report = module.summarize_status(legacy)
        self.assertEqual(legacy_report["run_id"], "b" * 32)
        self.assertEqual(legacy_report["waiting_records"], [
            {"stage": "requirements", "attempt": 1, "classification": "issue_required"}
        ])
        self.assertEqual(legacy_report["unknown_reason_records"][0]["record_type"], "legacy_attempt_history_unavailable")


class RelatedTestPlanTests(unittest.TestCase):
    script = SCRIPTS / "plan_related_tests.py"
    planner = "scripts/plan_related_tests.py"
    package = "plugins/factory/factory/"
    risk = package + "risk.py"
    evaluation = "scripts/factory_eval.py"
    risk_tests = {"test_change_risk", "test_risk_approval", "test_recipe_approval", "test_receipt_recovery"}
    eval_tests = {"test_factory_eval", "test_factory_review_eval", "test_mutation_check"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo"
        _repository(self.root)
        self.assertTrue(self.script.is_file(), "the read-only planner is not implemented")
        self.write(self.planner, self.script.read_text(encoding="utf-8"))
        self.write(self.risk)
        self.write(self.evaluation)
        for test in ROOT.glob("tests/test_*.py"):
            self.write("tests/" + test.name)

    def write(self, name, text="# fixture\n"):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")

    def commit(self):
        _git(self.root, "add", "--all")
        _git(self.root, "commit", "-m", "fixture")
        return _git(self.root, "rev-parse", "HEAD")

    def plan(self, base, head, *options):
        command = [sys.executable, "-I", str(self.script), "--base", base, "--head", head, *options]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual((plan["base"], plan["head"]), (base, head))
        self.assertIs(plan["executed"], False)
        self.assertEqual(plan["candidates"], sorted(set(plan["candidates"])))
        self.assertTrue(all(plan["reasons"][name] for name in plan["candidates"]))
        self.assertIs(plan["full_required"], bool(plan["unresolved"]))
        return plan

    def replay(self, paths, modules, *, added=()):
        # Replay the first-parent path delta against a base that has the reviewed map.
        changes = paths + ["tests/" + name + ".py" for name in modules]
        for name in changes:
            if name in added:
                (self.root / name).unlink(missing_ok=True)
            else:
                self.write(name)
        base = self.commit()
        for name in changes:
            self.write(name, "# changed\n")
        plan = self.plan(base, self.commit())
        self.assertEqual(plan["changed_paths"], sorted(changes))
        self.assertTrue(set(modules) <= set(plan["candidates"]))
        return plan

    def test_pr_141_scope_and_policy(self):
        plan = self.replay([
            "docs/issue-intake.md", "docs/runtime-controls.md", "formal/self_host_policy_vectors.json",
            *(self.package + name + ".py" for name in ("branch", "cli", "self_host", "state", "workflow")),
        ], ["test_branch", "test_business_workflow", "test_cli", "test_failure_classification",
            "test_issue_scope_workflow", "test_state", "test_workflow"],
            added=["tests/test_issue_scope_workflow.py"])
        self.assertTrue({"test_self_host_policy", "test_self_host_runner"} <= set(plan["candidates"]))
        self.assertTrue(plan["full_required"])

    def test_pr_142_compatibility(self):
        plan = self.replay([
            "docs/change-risk.md", "docs/compatibility.md", "docs/traceability.md",
            "plugins/factory/skills/graph/SKILL.md",
            *(self.package + name + ".py" for name in
              ("cli", "knowledge", "knowledge_trace", "risk", "sources", "workflow")),
        ], ["test_change_risk", "test_cli", "test_delivery", "test_knowledge_trace",
            "test_risk_approval", "test_source_workflow", "test_sources", "test_workflow"])
        self.assertTrue(self.risk_tests <= set(plan["candidates"]))
        self.assertTrue(plan["full_required"])

    def test_planner_dependencies_and_shared_fixtures_individually_require_full(self):
        paths = [self.package + name + ".py" for name in ("sources", "state", "knowledge", "workflow")]
        paths.append("tests/test_workflow.py")
        for path in paths:
            self.write(path)
        base = self.commit()
        for path in paths:
            with self.subTest(path=path):
                self.write(path, "# changed\n")
                head = self.commit()
                plan = self.plan(base, head)
                self.assertEqual(plan["changed_paths"], [path])
                self.assertIn("test_operator_scripts", plan["candidates"])
                self.assertIn("base_map:" + path, plan["reasons"]["test_operator_scripts"])
                if path == self.package + "workflow.py":
                    self.assertIn("test_risk_approval", plan["candidates"])
                self.assertIn("verification_control:" + path, plan["unresolved"])
                self.assertTrue(plan["full_required"])
            base = head

    def test_prior_map_stays_authoritative_when_planner_dependency_changes(self):
        path = self.package + "workflow.py"
        self.write(path)
        self.write(self.planner, f"TEST_MAP = {{'{path}': ['test_workflow']}}\n")
        base = self.commit()
        self.write(path, "# changed\n")
        plan = self.plan(base, self.commit())
        self.assertEqual(plan["candidates"], ["test_workflow"])
        self.assertTrue(plan["full_required"])

    def test_pr_151_evaluation(self):
        plan = self.replay([self.evaluation, "scripts/factory_recipe_check.py", "scripts/factory_review_eval.py"],
                           ["test_factory_review_eval", "test_operator_scripts"])
        self.assertEqual(set(plan["candidates"]), self.eval_tests | {"test_operator_scripts"})
        self.assertFalse(plan["full_required"])

    def test_union_reproducible_despite_dirty_tree(self):
        base = self.commit()
        for name in (self.risk, self.evaluation):
            self.write(name, "raise AssertionError()\n")
        head = self.commit()
        plan = self.plan(base, head)
        self.assertEqual(set(plan["candidates"]), self.risk_tests | self.eval_tests)
        self.assertFalse(plan["full_required"])
        self.write(self.planner, "raise AssertionError()\n")
        self.write("tests/test_new.py")
        self.assertEqual(self.plan(base, head), plan)

    def test_head_cannot_replace_selection_or_execute(self):
        base = self.commit()
        self.write(self.risk, "# changed\n")
        self.write(self.planner, "TEST_MAP = {}\nopen('unexpected', 'w').close()\n")
        plan = self.plan(base, self.commit())
        self.assertFalse((self.root / "unexpected").exists())
        self.assertTrue(self.risk_tests <= set(plan["candidates"]))
        self.assertTrue(plan["full_required"])

    def test_base_without_map_or_with_nonliteral_cannot_supply_authority(self):
        for body in (None, "TEST_MAP = open('unexpected', 'w')\n"):
            with self.subTest(body=body):
                if body is None:
                    (self.root / self.planner).unlink()
                else:
                    self.write(self.planner, body)
                base = self.commit()
                self.write(self.risk, f"# {base}\n")
                plan = self.plan(base, self.commit())
                self.assertTrue(plan["full_required"])
                self.assertEqual(plan["candidates"], [])
                self.assertFalse((self.root / "unexpected").exists())

    def test_rename_deleted_test_unmapped_and_empty(self):
        base = self.commit()
        self.assertTrue(self.plan(base, base)["full_required"])
        renamed = self.risk + ".moved"
        (self.root / self.risk).rename(self.root / renamed)
        deleted = "tests/test_risk_approval.py"
        (self.root / deleted).unlink()
        plan = self.plan(base, self.commit())
        self.assertEqual(plan["changed_paths"], sorted([self.risk, renamed, deleted]))
        self.assertTrue(plan["full_required"])
        self.assertIn("test_self_host_policy", plan["candidates"])
        self.assertIn("test_change_risk", plan["candidates"])
        self.assertNotIn("test_risk_approval", plan["candidates"])

    def test_unmapped_modification_requires_full_even_with_other_candidates(self):
        self.write("other.py")
        base = self.commit()
        self.write("other.py", "# changed\n")
        self.write(self.risk, "# changed\n")
        plan = self.plan(base, self.commit())
        self.assertTrue(plan["full_required"])
        self.assertTrue(self.risk_tests <= set(plan["candidates"]))

    def test_selector_refuses_refs_and_unsafe_paths(self):
        base = self.commit()
        # Exercise the reserved name in Git only, never on the host filesystem.
        oid = _git(self.root, "rev-parse", base + ":" + self.risk)
        _git(self.root, "update-index", "--add", "--cacheinfo", f"100644,{oid},tests/CON.py")
        _git(self.root, "commit", "-m", "reserved path")
        head = _git(self.root, "rev-parse", "HEAD")
        for value in ("HEAD", base[:8], head):
            with self.subTest(value=value):
                proc = subprocess.run(
                    [sys.executable, "-I", str(self.script), "--base", base, "--head", value],
                    cwd=self.root, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(proc.returncode, 2)
                result = json.loads(proc.stdout)
                self.assertIs(result["executed"], False)
                self.assertTrue(result["full_required"])

    def test_verification_changes_and_missing_graph_keep_mapped_candidates(self):
        path = "scripts/factory_verify.py"
        self.write(path)
        base = self.commit()
        self.write(self.risk, "# changed\n")
        self.write(path, "# changed\n")
        plan = self.plan(base, self.commit(), "--graph-run", "a" * 32)
        self.assertIn("verification_control:" + path, plan["unresolved"])
        self.assertIn("graph_unavailable", plan["unresolved"])
        self.assertTrue(self.risk_tests <= set(plan["candidates"]))

    def commit_risk_only(self, base):
        # Exclude generated graph assets even if the workflow staged them.
        _git(self.root, "commit", "--only", "-m", "risk change", "--", self.risk)
        head = _git(self.root, "rev-parse", "HEAD")
        self.assertEqual(_git(self.root, "diff", "--name-only", base, head), self.risk)
        return head

    def graph(self):
        from factory.workflow import Factory
        from test_workflow import FixtureAgents, recipe

        factory = Factory(Repository(self.root), FixtureAgents(), recipe())
        run = factory.new_run()
        for stage in ("analyze", "graph"):
            factory.run_stage(run, stage)
            factory.store.get_artifact(run, stage)
        return run

    def test_reviewed_graph_adds_only_at_matching_revision(self):
        self.write("tests/test_neighbor.py", "import plugins.factory.factory.risk\n")
        base = self.commit()
        run = self.graph()
        self.write(self.risk, "# changed\n")
        head = self.commit_risk_only(base)
        plan = self.plan(base, head, "--graph-run", run)
        self.assertEqual(plan["changed_paths"], [self.risk])
        self.assertEqual(set(plan["candidates"]), self.risk_tests | {"test_neighbor"})
        self.assertFalse(plan["full_required"], plan["unresolved"])
        self.write(self.risk, "# changed twice\n")
        stale = self.plan(head, self.commit_risk_only(head), "--graph-run", run)
        self.assertEqual(stale["changed_paths"], [self.risk])
        self.assertTrue(stale["full_required"])
        self.assertEqual(set(stale["candidates"]), self.risk_tests)

    def test_graph_depth_cutoff_requires_full(self):
        parent = "plugins.factory.factory.risk"
        for index in range(20):
            self.write(f"dep{index}.py", f"import {parent}\n")
            parent = f"dep{index}"
        self.write("tests/test_distant.py", f"import {parent}\n")
        base = self.commit()
        run = self.graph()
        self.write(self.risk, "# changed\n")
        plan = self.plan(base, self.commit_risk_only(base), "--graph-run", run)
        self.assertEqual(plan["changed_paths"], [self.risk])
        self.assertIn("graph_depth_limit", plan["unresolved"])
        self.assertTrue(plan["full_required"])
        self.assertTrue(self.risk_tests <= set(plan["candidates"]))


if __name__ == "__main__":
    unittest.main()
