"""The repository's own tests are mandatory and run before the implement review."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from factory import agents, branch, preview, queue_dispatch, retry_policy, runtime_profile, workflow
from factory.sources import Repository
from factory.state import AutoRepairStopped, StateError

import test_auto_repair as repair
import test_workflow as base
from test_branch import isolate_git_environment


def setUpModule():
    temporary = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(temporary.cleanup)
    module = types.SimpleNamespace(addCleanup=unittest.addModuleCleanup)
    isolate_git_environment(module, Path(temporary.name))


def recipe(**extra):
    check = lambda identifier, category, argv: {
        "id": identifier, "category": category, "description": identifier, "argv": argv,
    }
    return {
        "version": 1, "image": "local-image:1", "argv": ["node", "server.js"], "port": 8000,
        "health_path": "/",
        "checks": [
            check("repo-test", "static", ["npm", "test"]),
            check("accept", "acceptance", ["true"]),
            check("red", "red_team", ["true"]),
        ],
        **extra,
    }


def init_repo(root: Path, files: dict[str, str]) -> Repository:
    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content, encoding="utf-8")
    git("add", *files)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-qm", "base")
    return Repository(root)


class RecipeTests(unittest.TestCase):
    def test_limits_and_designation_are_bounded_and_optional(self):
        plain = preview.normalize_recipe(recipe())
        self.assertNotIn("sandbox", plain)
        self.assertNotIn("repository_test", plain)
        raised = preview.normalize_recipe(recipe(sandbox={"memory_mb": 4096, "tmpfs_mb": 1024}))
        self.assertEqual(
            raised["sandbox"], {"memory_mb": 4096, "cpus": 1, "pids": 64, "tmpfs_mb": 1024}
        )
        for bad in ({}, {"memory_mb": 256}, {"memory_mb": 16384}, {"cpus": 9}, {"pids": True}, {"disk": 1}):
            with self.assertRaises(preview.PreviewError, msg=bad):
                preview.normalize_recipe(recipe(sandbox=bad))
        for bad in ({}, {"check_id": "missing"}, {"check_id": "repo-test", "waive_reason": "x"},
                    {"waive_reason": ""}):
            with self.assertRaises(preview.PreviewError, msg=bad):
                preview.normalize_recipe(recipe(repository_test=bad))

    def test_only_the_designated_check_may_run_long(self):
        value = recipe(repository_test={"check_id": "repo-test"})
        value["checks"][0]["timeout_seconds"] = 900
        preview.normalize_recipe(value)
        value["checks"][1]["timeout_seconds"] = 900
        with self.assertRaises(preview.PreviewError):
            preview.normalize_recipe(value)

    def test_the_designated_argv_must_end_with_the_test_command(self):
        for argv in (["npm", "test"], ["npm", "run", "test"], ["node", "--run", "test"],
                     ["sh", "-c", "cp -r /workspace /tmp/w && cd /tmp/w && npm test"],
                     ["bash", "-ec", "cd /tmp/w\nexec npm test\n"]):
            self.assertTrue(preview.runs_test_command(argv), argv)
        for argv in (["npm", "run", "lint"], ["node", "--test", "test/a.mjs"], ["echo", "npm", "test"],
                     ["sh", "-c", "echo npm test"], ["sh", "-c", "npm test || true"],
                     ["sh", "-c", "npm test; exit 0"], ["sh", "-c", "npm test -- one.mjs"],
                     ["sh", "-c", "exit 0\nnpm test"], ["sh", "-c", "true ||\nnpm test"],
                     ["sh", "-c", "cat <<E\nnpm test"], ["sh", "-c", "echo \\\nnpm test"],
                     ["sh", "-c", "npm(){ :; }\nnpm test"], ["sh", "-c", "true # setup; npm test"]):
            self.assertFalse(preview.runs_test_command(argv), argv)

    def test_output_tail_drops_credentials_and_control_characters(self):
        tail = preview.safe_output_tail({
            "stdout": "\x1b[31mfail\x1b[0m\ntoken=abcdef123456\nlast line\n", "stderr": "",
        })
        self.assertIn("fail", tail)
        self.assertIn("last line", tail)
        self.assertNotIn("abcdef123456", tail)
        self.assertNotIn("\x1b", tail)

    def test_bounded_process_can_keep_the_tail(self):
        result = preview._bounded_process(
            ["sh", "-c", "printf 'head-0123456789-tail'"], timeout=10, output_limit=4, keep_tail=True
        )
        self.assertEqual((result["stdout"], result["stdout_truncated"]), ("tail", True))


class DockerRunTests(unittest.TestCase):
    def run_test(self, result, **extra):
        value = recipe(repository_test={"check_id": "repo-test"}, **extra)
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.RepositoryTestDeployment(Path(temporary), value)
            deployment.image_id = "sha256:" + "0" * 64
            seen = []

            def docker(*args, **options):
                seen.append((args, options))
                return {"returncode": 0, "timed_out": False, "stdout": "", "stderr": "", **result}

            deployment._docker = docker
            return deployment.run_test(), seen[0][0], deployment

    def test_the_server_is_not_started_and_isolation_and_limits_apply(self):
        outcome, args, _ = self.run_test({}, sandbox={"memory_mb": 4096, "cpus": 4, "pids": 1024})
        self.assertTrue(outcome["passed"])
        for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--user=65534:65534",
                     "--memory=4096m", "--cpus=4", "--pids-limit=1024", "--entrypoint=npm"):
            self.assertIn(flag, args)
        self.assertIn("--no-healthcheck", args)
        self.assertNotIn("--detach", args)
        self.assertNotIn("server.js", args)
        self.assertEqual(args[-1], "test")

    def test_a_failing_command_fails_and_a_docker_error_is_not_a_result(self):
        outcome, _, _ = self.run_test({"returncode": 1, "stdout": "1 failing"})
        self.assertFalse(outcome["passed"])
        self.assertIn("1 failing", outcome["output"])
        with self.assertRaises(preview.PreviewError):
            self.run_test({"returncode": 125, "stderr": "docker: Error response from daemon: x"})

    def test_a_timeout_is_a_failure_and_the_container_is_still_looked_for(self):
        outcome, _, deployment = self.run_test({"returncode": -9, "timed_out": True})
        self.assertFalse(outcome["passed"])
        self.assertTrue(deployment._start_unconfirmed)


    def test_zero_reported_tests_is_not_a_pass(self):
        outcome, _, _ = self.run_test({"stdout": "\u2139 tests 0\n\u2139 pass 0\n"})
        self.assertFalse(outcome["passed"])
        self.assertIn("0 tests", outcome["output"])
        outcome, _, _ = self.run_test({"stdout": "\x1b[34m\u2139 tests 0\x1b[39m\n"})
        self.assertFalse(outcome["passed"])
        outcome, _, _ = self.run_test({"stdout": "# tests 3\n"})
        self.assertEqual((outcome["passed"], outcome["reported_tests"]), (True, 3))

    def test_the_container_has_the_owner_labels_of_its_run(self):
        value = recipe(repository_test={"check_id": "repo-test"})
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.RepositoryTestDeployment(Path(temporary), value, run_id="a" * 32)
            deployment.image_id = "sha256:" + "0" * 64
            seen = []
            deployment._docker = lambda *args, **options: seen.append(args) or {
                "returncode": 0, "timed_out": False, "stdout": "", "stderr": ""}
            with mock.patch.object(preview.time, "time", return_value=1000):
                deployment.run_test()
        (command,) = [args for args in seen if "run" in args]
        self.assertIn("dark-factory.run_id=" + "a" * 32, command)
        self.assertIn("dark-factory.kind=repository-test", command)
        labels = dict(item.split("=", 1) for item in command if item.startswith("dark-factory."))
        # run_residue accepts whole seconds only.
        self.assertRegex(labels["dark-factory.expires_at"], r"\A[0-9]{1,12}\Z")
        self.assertGreater(int(labels["dark-factory.expires_at"]), 1000)


    def test_only_expired_test_containers_of_the_run_are_removed_before_a_test(self):
        value = recipe(repository_test={"check_id": "repo-test"})
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.RepositoryTestDeployment(Path(temporary), value, run_id="a" * 32)
            deployment.image_id = "sha256:" + "0" * 64
            seen = []

            def docker(*args, **options):
                seen.append(args)
                listing = f"{'1' * 64} 999\n{'2' * 64} 5000\nnot-an-id 1\n" if args[0] == "ps" else ""
                return {"returncode": 0, "timed_out": False, "stdout": listing, "stderr": ""}

            deployment._docker = docker
            with mock.patch.object(preview.time, "time", return_value=1000):
                deployment.run_test()
        self.assertIn("label=dark-factory.run_id=" + "a" * 32, seen[0])
        self.assertIn("label=dark-factory.kind=repository-test", seen[0])
        self.assertEqual([args for args in seen if args[0] == "rm"], [("rm", "--force", "1" * 64)])


class BypassTests(unittest.TestCase):
    PACKAGE = {"scripts": {"test": "npm run unit", "unit": "node --test", "build": "x"}}

    def test_flags_around_a_script_call_do_not_hide_it(self):
        for call in ("npm run --silent unit", "npm run -s unit", "npm -s run unit", "npm run unit --silent"):
            base = {"scripts": {"test": call, "unit": "node --test"}}
            changed = json.dumps({"scripts": {"test": call, "unit": "true"}})
            with self.subTest(call=call):
                self.assertIsNotNone(self.reason("package.json", changed, base))

    def test_slash_names_and_patterns_are_followed(self):
        for call, name in (("npm run test/unit", "test/unit"), ("run-s test:*", "test:unit")):
            scripts = {"test": call, name: "node --test"}
            changed = json.dumps({"scripts": {**scripts, name: "true"}})
            with self.subTest(call=call):
                self.assertIsNotNone(self.reason("package.json", changed, {"scripts": scripts}))

    def test_hooks_of_a_called_script_are_followed_whatever_its_name(self):
        scripts = {"test": "npm run preflight", "preflight": "node --test", "prepreflight": "echo ok"}
        changed = json.dumps({"scripts": {**scripts, "prepreflight": "exit 1"}})
        self.assertIsNotNone(self.reason("package.json", changed, {"scripts": scripts}))

    def test_node_test_dash_filenames_are_test_files(self):
        for path in ("test-login.js", "src/test-a.mjs", "lib/test-b.cjs"):
            self.assertIsNotNone(workflow._TEST_FILE_RE.search(path), path)
        self.assertIsNone(workflow._TEST_FILE_RE.search("src/latest-news.js"))

    def reason(self, path, content, package=None):
        with tempfile.TemporaryDirectory() as temporary:
            repo = init_repo(Path(temporary), {
                "package.json": json.dumps(package or self.PACKAGE), "test/a.test.mjs": "x", "src/a.js": "x",
            })
            return workflow._test_bypass_reason(repo, repo.revision, [{"path": path, "content": content}])

    def test_changes_that_would_skip_the_tests_are_refused(self):
        def package(**scripts):
            return json.dumps({"scripts": {**self.PACKAGE["scripts"], **scripts}})

        for path, content in (
            ("package.json", package(test="true")), ("package.json", package(pretest="exit 0")),
            ("package.json", package(posttest="true")), ("package.json", package(unit="true")),
            ("package.json", "not json"), ("package.json", None), (".npmrc", "script-shell=/bin/true"),
            ("test/a.test.mjs", None),
        ):
            self.assertIsNotNone(self.reason(path, content), (path, content))
        for path, content in (
            ("package.json", package(build="y")), ("src/a.js", None), ("test/a.test.mjs", "changed"),
        ):
            self.assertIsNone(self.reason(path, content), (path, content))


class SubsetRecipeTests(unittest.TestCase):
    def test_a_designation_goes_with_its_check_and_operator_recipes_stay_strict(self):
        value = recipe(repository_test={"check_id": "repo-test"})
        value["checks"][0]["timeout_seconds"] = 900
        full = preview.normalize_recipe(value)
        without = preview.normalize_recipe(preview.subset_recipe(full, full["checks"][1:]))
        self.assertNotIn("repository_test", without)
        kept = preview.normalize_recipe(preview.subset_recipe(full, full["checks"][:1]))
        self.assertEqual(kept["repository_test"], {"check_id": "repo-test"})
        waived = preview.normalize_recipe(recipe(repository_test={"waive_reason": "x"}))
        self.assertEqual(
            preview.subset_recipe(waived, waived["checks"][:1])["repository_test"], {"waive_reason": "x"}
        )
        with self.assertRaises(preview.PreviewError):
            preview.normalize_recipe(dict(full, checks=full["checks"][1:]))


class PrivateKeyTailTests(unittest.TestCase):
    # Built in pieces so that this file does not look like it holds a key.
    BEGIN, END = ("-----" + word + " RSA PRIVATE" + " KEY-----" for word in ("BEGIN", "END"))
    BODY = "\n".join(["Qm9keU1hcmtlcg" * 4] * 3) + "\nc2hvcnRUYWls"

    def tail(self, text):
        return preview.safe_output_tail({"stdout": text, "stderr": ""})

    def test_a_key_with_a_truncated_marker_does_not_survive(self):
        for text in (
            f"{self.BODY}\n{self.END}\nafter",  # BEGIN cut off
            f"before\n{self.BEGIN}\n{self.BODY}",  # stopped before END
            self.BODY,  # both cut off
            f"log: x\n{self.END}\nafter",
        ):
            tail = self.tail(text)
            self.assertNotIn("Qm9keU1hcmtlcg", tail, text)
        self.assertIn("after", self.tail(f"{self.BODY}\n{self.END}\nafter"))
        self.assertNotIn("c2hvcnRUYWls", self.tail(f"{self.BODY}\n{self.END}\nafter"))
        self.assertIn("before", self.tail(f"before\n{self.BEGIN}\n{self.BODY}"))


class OutputCredentialTests(unittest.TestCase):
    def test_quoted_fields_and_bare_schemes_are_withheld(self):
        value = "abc123" + "DEF456ghi"
        for line in (f'  "Authorization": "Bearer {value}",', f"  'set-cookie': 'sid={value}'",
                     f"sent Bearer {value}", f"sent basic {value}="):
            self.assertNotIn(value, preview.safe_output_tail({"stdout": line, "stderr": ""}), line)
        letters = "abcdefgh" + "ijklmnop"
        self.assertNotIn(letters, preview.safe_output_tail({"stdout": f"Bearer {letters}", "stderr": ""}))
        plain = "a basic functionality test of the bearer endpoint"
        self.assertIn(plain, preview.safe_output_tail({"stdout": plain, "stderr": ""}))


class LongNameCredentialTests(unittest.TestCase):
    def tail(self, text, **extra):
        return preview.safe_output_tail({"stdout": text, "stderr": "", **extra})

    def test_compound_names_and_options_are_withheld(self):
        for line in ("SECRET_KEY=v4lue9", "DJANGO_SECRET_KEY = 'v4lue9'", '{"apiSecret": "v4lue9"}',
                     "{ apiSecret: 'v4lue9' }", '"clientSecretKey":"v4lue9"', "mysql --password v4lue9",
                     "cli --token v4lue9", "cli --api-key=v4lue9", "['--client-secret', 'v4lue9']",
                     "SECRET_KEY =\n  v4lue9"):
            self.assertNotIn("v4lue9", self.tail(line), line)
        for line in ("at test/password.test.mjs:5:1", "cli --token --verbose", "token count is 3"):
            self.assertIn(line, self.tail(line))

    def test_a_first_line_cut_by_the_size_limit_is_dropped(self):
        for text in ("ssword=v4lue9\nok 1", "word:\n  v4lue9\nok 1", "KEY: |\n  one\n  v4lue9\nok 1",
                     "password: |\n\n  v4lue9\nok 1", "word: |\n  one\n\n  v4lue9\nok 1",
                     "word:\n \n\nv4lue9\nok 1", "v4lue9"):
            tail = self.tail(text, stdout_truncated=True)
            self.assertNotIn("v4lue9", tail, text)
            self.assertEqual("ok 1" in tail, "ok 1" in text, text)
        self.assertIn("first line", self.tail("first line\nok 1"))


class NotStartedTests(unittest.TestCase):
    def test_a_command_that_never_started_leaves_no_start_to_confirm(self):
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.RepositoryTestDeployment(
                Path(temporary), recipe(repository_test={"check_id": "repo-test"})
            )
            deployment.image_id = "sha256:" + "0" * 64

            def docker(*args, **options):
                raise preview.PreviewStoppedError("lost", started=False)

            deployment._docker = docker
            with self.assertRaises(preview.PreviewStoppedError):
                deployment.run_test()
        self.assertFalse(deployment._start_unconfirmed)

    def test_one_suite_without_tests_fails_the_run(self):
        outcome, _, _ = DockerRunTests.run_test(self, {"stdout": "# tests 4\n# tests 0\n"})
        self.assertFalse(outcome["passed"])


class TimedOutContainerTests(unittest.TestCase):
    def test_a_created_container_that_removed_itself_is_a_timeout_not_unavailable(self):
        value = recipe(repository_test={"check_id": "repo-test"})
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.RepositoryTestDeployment(Path(temporary), value)
            deployment.image_id = "sha256:" + "0" * 64

            def docker(*args, **options):
                if args[0] == "run":
                    cidfile = next(a for a in args if a.startswith("--cidfile=")).split("=", 1)[1]
                    Path(cidfile).write_text("c" * 64)
                    return {"returncode": -9, "timed_out": True, "stdout": "", "stderr": ""}
                gone = 0 if args[0] == "ps" else 1
                return {"returncode": gone, "timed_out": False, "stdout": "", "stderr": ""}

            deployment._docker = docker
            deployment.context, deployment._docker_host, deployment._environment = "fake", "unix:///fake", {}
            self.assertTrue(deployment.run_test()["timed_out"])
            deployment.close()
        self.assertEqual(deployment.cleanup_status["status"], "removed")


class MultilineCredentialTests(unittest.TestCase):
    def test_a_value_on_the_line_after_its_name_is_withheld(self):
        value = "hunter2" + "-value"
        for text in (
            f'  "password":\n    "{value}",', f"token =\n{value}", f"secret: '\n{value}'",
            f"DATABASE_PASSWORD=\n  {value}", f"DATABASE_PASSWORD={value}", f"password: |\n  first\n  {value}",
            f"API_KEY: >+\n\n    {value}",
        ):
            self.assertNotIn(value, preview.safe_output_tail({"stdout": text, "stderr": ""}), text)


class Agents:
    def __init__(self):
        self.calls = []

    def respond(self, *args, **kwargs):
        self.calls.append(args)
        raise AssertionError("no model call expected")


class GateTests(unittest.TestCase):
    def factory(self, files, value):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = init_repo(Path(temporary.name), files)
        agents_ = Agents()
        return workflow.Factory(repo, agents_, value), repo, agents_

    def test_a_declared_test_command_must_be_designated_or_waived_before_model_calls(self):
        package = {"package.json": json.dumps({"scripts": {"test": "node --test"}})}
        factory, repo, agents_ = self.factory(package, recipe())
        with self.assertRaises(workflow.RepositoryTestRequiredError):
            factory.require_repository_test(repo.revision)
        run_id = factory.new_run()
        with self.assertRaises(workflow.RepositoryTestRequiredError):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(agents_.calls, [])
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["attempts"], 0)
        for designation in ({"check_id": "repo-test"}, {"waive_reason": "needs a network service"}):
            factory, repo, _ = self.factory(package, recipe(repository_test=designation))
            factory.require_repository_test(repo.revision)
        factory, repo, _ = self.factory(package, recipe(repository_test={"check_id": "accept"}))
        with self.assertRaises(workflow.RepositoryTestRequiredError):
            factory.require_repository_test(repo.revision)

    def test_repositories_without_a_test_script_need_nothing(self):
        placeholder = 'echo "Error: no test specified" && exit 1'
        for files in ({"a.txt": "a"}, {"package.json": "{}"},
                      {"package.json": json.dumps({"scripts": {"test": placeholder}})}):
            factory, repo, _ = self.factory(files, recipe())
            factory.require_repository_test(repo.revision)
        factory, repo, _ = self.factory({"package.json": "not json"}, recipe())
        with self.assertRaises(workflow.RepositoryTestRequiredError):
            factory.require_repository_test(repo.revision)

    def test_candidate_snapshot_applies_the_edits_to_the_pinned_base(self):
        _, repo, _ = self.factory({"keep.txt": "old", "gone/only.txt": "x"}, None)
        edits = branch.validate_edits(repo, repo.revision, [
            {"path": "keep.txt", "content": "new"},
            {"path": "gone/only.txt", "content": None},
            {"path": "added/file.txt", "content": "added"},
        ])
        with tempfile.TemporaryDirectory() as temporary:
            target = branch.export_candidate_snapshot(
                repo, repo.revision, edits, Path(temporary).resolve() / "snapshot"
            )
            self.assertEqual((target / "keep.txt").read_text(), "new")
            self.assertEqual((target / "added/file.txt").read_text(), "added")
            self.assertFalse((target / "gone").exists())
            preview._snapshot_path(target)


class FakeDeployment:
    """Stands for the container: answers from a queue and records each tree."""

    results: list = []
    trees: list = []

    def __init__(self, snapshot, recipe, *, run_id=None):
        self.snapshot = Path(snapshot)

    image_id = "sha256:" + "0" * 64
    failure_output = "OUTPUT_CANARY lobby test failed"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run_test(self):
        FakeDeployment.trees.append((self.snapshot / "index.html").read_text())
        result = FakeDeployment.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return {"check_id": "html-structure", "passed": result, "exit_code": 0 if result else 1,
                "timed_out": False, "output": "" if result else self.failure_output}


class ImplementStageTests(unittest.TestCase):
    setUp = base.WorkflowTests.setUp
    git = base.WorkflowTests.git
    git_text = base.WorkflowTests.git_text
    write_issue = base.WorkflowTests.write_issue

    def prepared(self, *results, reviews=()):
        (self.repo.root / "package.json").write_text('{"scripts": {"test": "node --test"}}')
        self.git("add", "package.json")
        self.git("commit", "-qm", "declare tests")
        self.repo = Repository(self.repo.root)
        value = base.recipe()
        value["checks"][0]["argv"] = ["npm", "test"]
        value["repository_test"] = {"check_id": "html-structure"}
        self.assertTrue(preview.runs_test_command(value["checks"][0]["argv"]))
        model = repair.Agents("implement", reviews)
        factory = workflow.Factory(self.repo, model, value)
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        factory.triage_issue_intake(run_id)
        for stage in ("requirements", "spec"):
            factory.run_stage(run_id, stage)
        FakeDeployment.results = list(results)
        FakeDeployment.trees = []
        patcher = mock.patch.object(preview, "RepositoryTestDeployment", FakeDeployment)
        patcher.start()
        self.addCleanup(patcher.stop)
        return factory, model, run_id

    @staticmethod
    def calls(model, role):
        return [call for call in model.calls if (call["stage"], call["role"]) == ("implement", role)]

    def test_a_failed_test_skips_the_review_and_its_output_goes_to_the_next_worker(self):
        factory, model, run_id = self.prepared(True, False, True)  # base, candidate 1, candidate 2
        artifact = factory.run_stage(run_id, "implement")
        record = factory.store.load(run_id)["stages"]["implement"]
        self.assertEqual([item["status"] for item in record["history"]], ["failed", "passed"])
        self.assertEqual(record["history"][0]["failure_class"], "repository_test_failed")
        self.assertEqual(len(self.calls(model, "reviewer")), 1)
        first, second = self.calls(model, "worker")
        self.assertNotIn("repository_test_failure", first["data"])
        given = second["data"]["repository_test_failure"]
        self.assertEqual(given["failed_check_id"], "html-structure")
        self.assertIn("OUTPUT_CANARY", given["output_tail"])
        (kept,) = [item for item in given["candidate"] if item["path"] == "index.html"]
        self.assertIn("Checkout review 1", kept.get("diff", kept.get("content", "")))
        self.assertIn("repository_test_failure.candidate", second["instructions"])
        self.assertEqual(artifact["repository_test"], {"status": "passed", "check_id": "html-structure"})
        self.assertNotIn("OUTPUT_CANARY", json.dumps(factory.store.load(run_id)))
        self.assertNotIn("OUTPUT_CANARY", json.dumps(factory.status(run_id)))
        self.assertNotIn("Checkout review", FakeDeployment.trees[0])  # the unchanged base
        self.assertIn("Checkout review 1", FakeDeployment.trees[1])

    def test_a_summary_written_after_seeing_test_output_is_not_saved(self):
        factory, model, run_id = self.prepared(True, False, True)
        respond = model.respond

        def echo(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if (stage, role) == ("implement", "worker") and "repository_test_failure" in data:
                response = {**response, "summary": data["repository_test_failure"]["output_tail"]}
            return response, metadata

        model.respond = echo
        artifact = factory.run_stage(run_id, "implement")
        self.assertEqual(artifact["summary"], workflow.REVISED_AFTER_TEST_SUMMARY)
        (review,) = self.calls(model, "reviewer")
        for saved in (artifact, review["data"], factory.store.load(run_id), factory.status(run_id)):
            self.assertNotIn("OUTPUT_CANARY", json.dumps(saved))
        self.assertIn("it passed; artifact.repository_test", review["instructions"])

    def test_text_written_after_test_output_reaches_no_later_review_and_is_not_saved(self):
        # The candidate written after a test failure is blocked, then reviewed against.
        factory, model, run_id = self.prepared(True, False, True, True, reviews=["block"])
        respond = model.respond

        def echo(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if (stage, role) == ("implement", "worker") and "repository_test_failure" in data:
                response = {**response, "summary": data["repository_test_failure"]["output_tail"]}
            return response, metadata

        model.respond = echo
        artifact = factory.run_stage(run_id, "implement")
        history = factory.store.load(run_id)["stages"]["implement"]["history"]
        self.assertEqual([item["status"] for item in history], ["failed", "blocked", "passed"])
        blocked_review, retry_review = self.calls(model, "reviewer")
        self.assertIn("previous_attempt", retry_review["data"])
        for saved in (artifact, blocked_review["data"], retry_review["data"], factory.store.load(run_id),
                      factory.status(run_id), factory.store.implement_rejection(run_id, 2)):
            self.assertNotIn("OUTPUT_CANARY", json.dumps(saved))

    def test_a_retry_is_given_the_named_tests_and_the_edited_files(self):
        (self.repo.root / "test").mkdir()
        (self.repo.root / "test/lobby.test.mjs").write_text("LOBBY_TEST\n")
        self.git("add", "test")
        factory, model, run_id = self.prepared(True, False, True)
        with mock.patch.object(FakeDeployment, "failure_output",
                               "at file:///tmp/w/test/lobby.test.mjs:5:1 ../../etc/x.test.mjs test/absent.test.mjs"):
            factory.run_stage(run_id, "implement")
        first, second = self.calls(model, "worker")
        paths = lambda call: {item["path"]: item.get("content") for item in call["data"]["source_files"]}
        self.assertEqual(paths(second)["test/lobby.test.mjs"], "LOBBY_TEST\n")
        self.assertNotIn("test/absent.test.mjs", paths(second))
        self.assertIsInstance(paths(second)["index.html"], str)
        (kept,) = [i for i in second["data"]["repository_test_failure"]["candidate"] if i["path"] == "index.html"]
        self.assertIn("diff", kept)
        (review,) = self.calls(model, "reviewer")
        self.assertIn("LOBBY_TEST", json.dumps(review["data"]))

    def test_a_failure_saved_without_the_candidate_still_loads(self):
        factory, model, run_id = self.prepared(True, False, True)
        saved = factory.store.implement_test_failure
        older = lambda *args: {k: v for k, v in saved(*args).items() if k != "edits"}
        with mock.patch.object(factory.store, "implement_test_failure", older):
            factory.run_stage(run_id, "implement")
        given = self.calls(model, "worker")[1]["data"]["repository_test_failure"]
        self.assertNotIn("candidate", given)
        self.assertIn("OUTPUT_CANARY", given["output_tail"])

    def test_repair_stops_at_the_attempt_limit_without_a_review(self):
        factory, model, run_id = self.prepared(True, False, False, False)
        with self.assertRaises(AutoRepairStopped) as caught:
            factory.run_stage(run_id, "implement")
        self.assertEqual(caught.exception.code, "attempts_exhausted")
        self.assertEqual(self.calls(model, "reviewer"), [])

    def test_a_review_block_after_a_passing_test_is_still_a_block(self):
        factory, model, run_id = self.prepared(True, True, False, True, reviews=["block"])
        factory.run_stage(run_id, "implement")
        history = factory.store.load(run_id)["stages"]["implement"]["history"]
        self.assertEqual([item["status"] for item in history], ["blocked", "failed", "passed"])
        self.assertEqual(history[1]["failure_class"], "repository_test_failed")
        self.assertEqual(len(self.calls(model, "reviewer")), 2)  # none for the failed test
        third = self.calls(model, "worker")[2]
        self.assertIn("candidate", third["data"]["repository_test_failure"])
        # Only the findings of the older blocked candidate stay, and nothing says to start from it.
        self.assertNotIn("candidate", third["data"]["rejected_attempt"])
        self.assertTrue(third["data"]["rejected_attempt"]["reviewer_findings"])
        self.assertIn("older than the one in repository_test_failure", third["instructions"])
        self.assertNotIn("Start from the candidate shown in rejected_attempt", third["instructions"])
        self.assertIn("Start from it:", third["instructions"])
        second = self.calls(model, "worker")[1]
        self.assertIn("Start from the candidate shown in rejected_attempt", second["instructions"])
        # The reviewer of the retry sees the blocked candidate and findings, never test output.
        first_review, retry_review = self.calls(model, "reviewer")
        self.assertIn("previous_attempt", retry_review["data"])
        for review in (first_review, retry_review):
            shown = json.dumps(review["data"]) + review["instructions"]
            self.assertNotIn("OUTPUT_CANARY", shown)
            self.assertNotIn("repository_test_failure", shown)

    def test_the_premise_counts_a_failed_test_only_as_a_used_attempt(self):
        for name, results, reviews, asked in (
            ("two test failures", (True, False, False, True), (), 0),
            ("a block and a test failure", (True, True, False, True), ["block"], 1),
        ):
            with self.subTest(name):
                self.tearDown()
                self.doCleanups()
                self.asks_premise = True
                self.setUp()
                factory, model, run_id = self.prepared(*results, reviews=reviews)
                respond = model.respond
                premises = []

                def answer(stage, role, instructions, data, schema):
                    if schema is not workflow._PREMISE_SCHEMA:
                        return respond(stage, role, instructions, data, schema)
                    premises.append(data)
                    statement = data["repository_test_failure"]["output_tail"]
                    return ({"statement": statement, "path": "issue", "quote": ""},
                            {"session_id": "premise-session", "executor_kind": "fixture"})

                model.respond = answer
                factory.run_stage(run_id, "implement")
                self.assertEqual(len(premises), asked)
                third = self.calls(model, "worker")[2]
                self.assertEqual("premise_check" in third["data"], bool(asked))
                for saved in (factory.store.load(run_id), factory.status(run_id),
                              factory.store.premise_check(run_id, "implement")):
                    self.assertNotIn("OUTPUT_CANARY", json.dumps(saved))

    def test_a_failure_without_its_candidate_is_not_paired_with_an_older_one(self):
        factory, model, run_id = self.prepared(True, True, False, True, reviews=["block"])
        saved = factory.store.implement_test_failure
        older = lambda *args: {k: v for k, v in saved(*args).items() if k != "edits"}
        with mock.patch.object(factory.store, "implement_test_failure", older):
            factory.run_stage(run_id, "implement")
        third = self.calls(model, "worker")[2]
        self.assertNotIn("candidate", third["data"]["repository_test_failure"])
        self.assertNotIn("candidate", third["data"]["rejected_attempt"])
        self.assertNotIn("Start from", third["instructions"])

    def test_a_failing_base_uses_no_attempt_and_no_model_call(self):
        factory, model, run_id = self.prepared(False)
        with self.assertRaises(workflow.RepositoryTestBaselineError):
            factory.run_stage(run_id, "implement")
        self.assertEqual(self.calls(model, "worker"), [])
        self.assertEqual(factory.store.load(run_id)["stages"]["implement"]["attempts"], 0)

    def test_a_candidate_that_changes_the_test_script_is_not_run_or_reviewed(self):
        factory, model, run_id = self.prepared(True)
        with mock.patch.object(workflow, "_test_bypass_reason", return_value="BYPASS_REASON"):
            with self.assertRaises(AutoRepairStopped):
                factory.run_stage(run_id, "implement")
        self.assertEqual(self.calls(model, "reviewer"), [])
        self.assertEqual(len(FakeDeployment.trees), 1)  # only the base
        second = self.calls(model, "worker")[1]["data"]["repository_test_failure"]
        self.assertEqual(second["output_tail"], "BYPASS_REASON")

    def test_the_reviewer_sees_the_repository_test_result(self):
        factory, model, run_id = self.prepared(True, True)
        factory.run_stage(run_id, "implement")
        (review,) = self.calls(model, "reviewer")
        self.assertEqual(review["data"]["artifact"]["repository_test"]["status"], "passed")

    def test_without_docker_nothing_passes(self):
        factory, model, run_id = self.prepared(True, preview.PreviewError("local Docker Engine is unavailable"))
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        record = factory.store.load(run_id)["stages"]["implement"]
        self.assertEqual((record["status"], record["attempts"]), ("failed", 1))
        self.assertEqual(record["history"][0]["failure_class"], "repository_test_unavailable")
        self.assertEqual(self.calls(model, "reviewer"), [])


class RetryPolicyTests(unittest.TestCase):
    def record(self, *classes):
        history = [{"attempt": n, "status": "failed", "failure_class": c} for n, c in enumerate(classes, 1)]
        return {"status": "failed", "attempts": len(history), "history": history}

    def decide(self, record):
        return retry_policy.auto_repair_decision(
            record, max_attempts=3, last_review=None, deliverable=False, continued_from=None
        )

    def test_a_failed_repository_test_is_repaired_until_the_attempts_end(self):
        self.assertEqual(self.decide(self.record("repository_test_failed")), ("continue", "test_failed"))
        self.assertEqual(
            self.decide(self.record("repository_test_failed", "model_timeout")), ("continue", "test_failed")
        )
        self.assertEqual(
            self.decide(self.record(*["repository_test_failed"] * 3)), ("stop", "attempts_exhausted")
        )
        self.assertIsNone(self.decide(self.record("repository_test_unavailable")))
        self.assertIsNone(self.decide(self.record("repository_test_failed", "edit_rejected")))


class ClaudeEffortTests(unittest.TestCase):
    def test_default_and_override(self):
        with mock.patch.dict(os.environ, clear=False) as environment:
            environment.pop("FACTORY_CLAUDE_EFFORT", None)
            self.assertEqual(agents.ClaudeAgents(True).effort, "high")
            environment["FACTORY_CLAUDE_EFFORT"] = "low"
            self.assertEqual(agents.ClaudeAgents(True).effort, "low")
            self.assertEqual(agents.CodexAgents(True).effort, "high")
            environment["FACTORY_CLAUDE_EFFORT"] = "ultra"
            with self.assertRaises(agents.AgentRuntimeError):
                agents.ClaudeAgents(True)

    def test_queue_run_refuses_a_wrong_effort_before_it_claims_anything(self):
        with mock.patch.dict(os.environ, {"FACTORY_CLAUDE_EFFORT": "ultra"}):
            with self.assertRaises(agents.AgentRuntimeError):
                queue_dispatch.run(None, allow_model_data=True, agent_runtime="claude-code")

    def test_records_of_every_allowed_level_stay_readable(self):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            record = runtime_profile.make_call_record(
                stage="analyze", role="worker", executor_kind="claude-code", requested_effort=effort,
                requested_timeout_seconds=60, effective_timeout_seconds=60, elapsed_ms=1, outcome="completed",
            )
            self.assertEqual(runtime_profile.validate_call_record(record)["requested"]["effort"], effort)
        with self.assertRaises(runtime_profile.RuntimeProfileError):
            runtime_profile.make_call_record(
                stage="analyze", role="worker", executor_kind="codex-cli", requested_effort="ultra",
                requested_timeout_seconds=60, effective_timeout_seconds=60, elapsed_ms=1, outcome="completed",
            )


if __name__ == "__main__":
    unittest.main()
