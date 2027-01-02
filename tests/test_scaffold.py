"""Starter files for a repository that has no code yet (issue #210)."""

import contextlib
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_workflow as run_tests
from factory import cli, risk, scaffold, sources, workflow
from factory.sources import Repository
from factory.state import STAGES
from factory.workflow import Factory
from test_branch import isolate_git_environment


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
COMMON = [".gitignore", ".gitattributes", ".editorconfig", "README.md", "AGENTS.md", "CLAUDE.md"]
WORKFLOW = ".github/workflows/tests.yml"
FULL_PYTHON = [*COMMON, "pyproject.toml", WORKFLOW, "LICENSE.txt"]
FULL_NODE = [*COMMON, "package.json", WORKFLOW, "LICENSE.txt"]
ROLLBACK_PLAN = "Revert the candidate commit to the previous commit. Run the recorded checks again."


def options(language, *extra):
    return ["--language", language, *extra]


def everything(language):
    return options(language, "--manifest", "--ci", "--license", "mit", "--license-holder", "Example Holder")


class ScaffoldCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.template = isolate_git_environment(self, self.base)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "core.hooksPath", str(self.template))
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        self.confirmations = []

    def git(self, *args, root=None):
        return subprocess.run(
            ["git", "-C", str(root or self.root), *args], capture_output=True, check=True,
        ).stdout.decode("utf-8", "strict")

    def write(self, path, content="fixture\n"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))

    def commit(self, *paths, message="fixture"):
        self.git("add", "--", *paths)
        self.git("commit", "-m", message)

    def files(self):
        """Every entry of the working tree, links included, without Git metadata."""
        found = {}
        for directory, folders, names in os.walk(self.root):
            folders[:] = [name for name in folders if name != ".git"]
            for name in [*folders, *names]:
                path = Path(directory, name)
                relative = path.relative_to(self.root).as_posix()
                if path.is_symlink():
                    found[relative] = ("link", os.readlink(path))
                elif path.is_file():
                    found[relative] = ("file", path.read_bytes())
        return found

    def confirm(self, action, details=None):
        self.confirmations.append((action, details))

    def run_cli(self, *args, confirm=None, repo=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(cli, "confirm_on_terminal", confirm or self.confirm),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["scaffold", "--repo", str(repo or self.root), *args])
        output = stdout.getvalue() or stderr.getvalue()
        return code, json.loads(output)

    def assert_refused(self, reason, *args):
        before = self.files()
        code, output = self.run_cli(*args)
        self.assertEqual((code, output.get("error")), (1, reason), output)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.confirmations, [])
        return output

    @staticmethod
    def skipped(output):
        return {item["path"]: item["reason"] for item in output["skipped"]}


class PlanTests(ScaffoldCase):
    def test_the_plan_lists_every_file_and_writes_nothing(self):
        code, output = self.run_cli(*everything("python"))
        self.assertEqual(code, 0)
        self.assertEqual(output["state"], "plan")
        self.assertEqual(output["create"], FULL_PYTHON)
        self.assertEqual((output["skipped"], output["created"], output["failed"]), ([], [], []))
        self.assertIn("--apply", output["next_action"])
        self.assertEqual(self.files(), {})
        self.assertEqual(self.confirmations, [])
        self.assertNotIn(str(self.root), json.dumps(output))

    def test_a_plan_needs_no_language_and_offers_the_common_files(self):
        code, output = self.run_cli()
        self.assertEqual((code, output["create"]), (0, COMMON))

    def test_skip_leaves_a_file_out_and_claude_md_needs_agents_md(self):
        code, output = self.run_cli("--skip", ".editorconfig")
        self.assertEqual(self.skipped(output), {".editorconfig": "skipped_by_option"})
        code, output = self.run_cli("--skip", "AGENTS.md")
        self.assertEqual(self.skipped(output), {
            "AGENTS.md": "skipped_by_option", "CLAUDE.md": "agents_md_not_available"})
        self.write("AGENTS.md")
        code, output = self.run_cli("--skip", "AGENTS.md")
        self.assertEqual(self.skipped(output), {"AGENTS.md": "exists"})
        self.assertIn("CLAUDE.md", output["create"])

    def test_options_that_do_not_fit_are_refused(self):
        for args in (
            ("--apply",),
            ("--language", "none", "--manifest"),
            ("--language", "none", "--ci"),
            ("--ci",),
            ("--license", "mit"),
            ("--license-holder", "Someone"),
            ("--license", "mit", "--license-holder", "  "),
            ("--license", "mit", "--license-holder", "a\nb"),
            ("--license", "mit", "--license-holder", "x" * 101),
            ("--skip", "price.py"),
        ):
            with self.subTest(args=args):
                self.assert_refused("invalid_arguments", *args)


class ApplyTests(ScaffoldCase):
    def test_apply_shows_the_content_and_writes_lf_files_without_staging(self):
        code, output = self.run_cli(*everything("python"), "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(output["state"], "written")
        self.assertEqual(output["created"], FULL_PYTHON)
        self.assertEqual(output["failed"], [])
        self.assertEqual(len(self.confirmations), 1)
        details = self.confirmations[0][1]
        written = self.files()
        self.assertEqual(sorted(written), sorted(FULL_PYTHON))
        for path, (kind, data) in written.items():
            with self.subTest(path=path):
                self.assertEqual(kind, "file")
                self.assertNotIn(b"\r", data)
                self.assertTrue(data.endswith(b"\n"))
                self.assertIn(path, details)
                self.assertIn(data.decode("utf-8"), details)
        self.assertEqual(written["CLAUDE.md"][1], b"@AGENTS.md\n")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git("for-each-ref"), "")
        self.assertIn("commit", output["next_action"])

    def test_the_license_is_this_repository_s_mit_text(self):
        self.run_cli(*everything("node"), "--apply")
        text = (self.root / "LICENSE.txt").read_text(encoding="utf-8")
        ours = (REPOSITORY_ROOT / "LICENSE").read_text(encoding="utf-8").splitlines()
        lines = text.splitlines()
        self.assertEqual(lines[0], "MIT License")
        self.assertEqual(lines[2], f"Copyright (c) {datetime.date.today().year} Example Holder")
        self.assertEqual(lines[3:], ours[3:])

    def test_manifests_and_ignore_rules(self):
        self.run_cli(*everything("node"), "--apply")
        self.assertEqual(json.loads((self.root / "package.json").read_text()),
                         {"private": True, "scripts": {"test": "node --test"}})
        ignored = (self.root / ".gitignore").read_text()
        for line in (".DS_Store", ".env", "node_modules/", "dist/"):
            self.assertIn(line, ignored.splitlines())
        self.assertNotIn("__pycache__/", ignored)
        for language in ("python", "node"):
            with self.subTest(language=language):
                (self.root / ".gitignore").write_text(scaffold.templates(language)[".gitignore"])
                for path in ("codekb/graphs/graph.json", "codekb/docs/dependencies.md",
                             "codekb/issues/issue-1.json", "codekb/domain/knowledge.json"):
                    result = subprocess.run(["git", "-C", str(self.root), "check-ignore", "-q", path])
                    self.assertEqual(result.returncode, 1, path)

    def test_python_manifest(self):
        import tomllib

        self.run_cli(*everything("python"), "--apply")
        project = tomllib.loads((self.root / "pyproject.toml").read_text())["project"]
        self.assertEqual((project["name"], project["requires-python"]), ("app", ">=3.12"))
        headings = [line for line in (self.root / "README.md").read_text().splitlines() if line.startswith("## ")]
        self.assertEqual(headings, ["## 目的", "## 使う人", "## 最初の機能", "## 未決"])

    def test_the_workflows_are_read_only_and_pin_actions_like_this_repository(self):
        ours = (REPOSITORY_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        for language in ("python", "node"):
            with self.subTest(language=language):
                text = scaffold.templates(language, ci=True)[WORKFLOW]
                self.assertIn("pull_request:\n", text)
                self.assertIn("branches: [main]", text)
                self.assertNotIn("pull_request_target", text)
                self.assertIn("permissions:\n  contents: read\n", text)
                self.assertIn("persist-credentials: false", text)
                uses = [line.split("uses:")[1].split("#")[0].strip() for line in text.splitlines() if "uses:" in line]
                self.assertEqual(len(uses), 2 if language == "python" else 1)
                for action in uses:
                    self.assertRegex(action, r"@[0-9a-f]{40}\Z")
                    self.assertIn(action, ours)

    def test_templates_hold_no_secret_and_only_the_documented_risk_words(self):
        found = {}
        for language in ("none", "python", "node"):
            extra = language != "none"
            for path, text in scaffold.templates(language, manifest=extra, ci=extra, holder="Example").items():
                self.assertFalse(sources._contains_obvious_secret(text), path)
                self.assertNotRegex(text, r"(?m)^\s*(?:#(?!#| )|//)", path)
                for reason, pattern in risk._SENSITIVE_SIGNALS.items():
                    if pattern.search(f"{path}\n{text}"):
                        found.setdefault(path, set()).add(reason)
        # The CI permissions and the licence text ("Permission", "free of charge") are the documented
        # exceptions. LICENSE.txt is a document, so only the workflow can raise the risk of a change.
        self.assertEqual(found, {
            WORKFLOW: {"authentication_signal"},
            "LICENSE.txt": {"authentication_signal", "payment_or_refund_signal"}})

    def test_a_person_must_confirm(self):
        code, output = self.run_cli(*everything("python"), "--apply", confirm=self.refuse)
        self.assertEqual((code, output["error"]), (1, "human_confirmation_required"), output)
        self.assertEqual(self.files(), {})

    @staticmethod
    def refuse(action, details=None):
        raise cli.HumanConfirmationError("Human confirmation was not confirmed")

    def test_the_real_confirmation_refuses_without_a_terminal(self):
        with patch.object(cli, "_open_terminal", side_effect=OSError("no terminal")):
            code, output = self.run_cli(
                "--language", "none", "--apply", confirm=cli.confirm_on_terminal)
        self.assertEqual((code, output["error"]), (1, "human_confirmation_required"), output)
        self.assertEqual(self.files(), {})

    def test_a_change_during_the_confirmation_stops_the_write(self):
        def change(action, details=None):
            self.write(".gitignore", "mine\n")

        code, output = self.run_cli("--language", "none", "--apply", confirm=change)
        self.assertEqual((code, output["error"]), (1, "plan_changed"), output)
        self.assertEqual(self.files(), {".gitignore": ("file", b"mine\n")})

    def test_code_added_during_the_confirmation_stops_the_write(self):
        def add(action, details=None):
            self.write("app.py")

        code, output = self.run_cli("--language", "none", "--apply", confirm=add)
        self.assertEqual((code, output["error"]), (1, "repository_has_code"), output)
        self.assertEqual(sorted(self.files()), ["app.py"])

    def test_native_windows_lists_but_does_not_write(self):
        with patch("os.supports_dir_fd", set()):
            code, output = self.run_cli("--language", "none")
            self.assertEqual((code, output["state"]), (0, "plan"))
            code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual((code, output["error"]), (1, "unsupported_platform"), output)
        self.assertEqual(self.confirmations, [])
        self.assertEqual(self.files(), {})

    def test_a_failed_write_removes_only_its_own_file_and_a_rerun_completes(self):
        real = scaffold._write_all
        broken = scaffold.templates("none")[".editorconfig"].encode()

        def fail(descriptor, data):
            if data == broken:
                os.write(descriptor, data[:5])
                raise OSError("disk full")
            real(descriptor, data)

        with patch.object(scaffold, "_write_all", fail):
            code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual((code, output["state"]), (1, "incomplete"), output)
        self.assertEqual(output["created"], COMMON[:2])
        self.assertEqual(output["failed"], COMMON[2:])
        self.assertEqual(sorted(self.files()), sorted(COMMON[:2]))
        code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual((code, output["state"]), (0, "written"), output)
        self.assertEqual(output["created"], COMMON[2:])
        self.assertEqual(self.skipped(output), {".gitignore": "exists", ".gitattributes": "exists"})

    def test_nothing_left_to_create_asks_nothing(self):
        self.run_cli("--language", "none", "--apply")
        self.confirmations.clear()
        code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual((code, output["create"], output["created"]), (0, [], []))
        self.assertEqual(self.confirmations, [])


class ExistingFileTests(ScaffoldCase):
    def test_existing_files_stay_unchanged_and_are_reported(self):
        self.write("README.md", "my words\n")
        self.write(".gitignore", "secret.txt\n")
        self.write(WORKFLOW, "mine\n")
        (self.root / "package.json").mkdir()
        before = self.files()
        code, output = self.run_cli(*everything("node"), "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.skipped(output), {
            ".gitignore": "exists", "README.md": "exists", "package.json": "exists", WORKFLOW: "exists"})
        after = self.files()
        self.assertEqual({path: after[path] for path in before}, before)
        for path in self.skipped(output):
            self.assertNotIn(path, output["created"])

    def test_case_and_licence_variants_are_kept(self):
        self.write(".GitIgnore")
        self.write("readme.rst")
        self.write("Licence")
        code, output = self.run_cli(*everything("python"), "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.skipped(output), {
            ".gitignore": "name_collision", "README.md": "variant_exists", "LICENSE.txt": "variant_exists"})

    def test_other_licence_names(self):
        for name in ("COPYING", "UNLICENSE", "LICENSE-MIT.txt", "LICENSE.md"):
            with self.subTest(name=name):
                self.write(name)
                code, output = self.run_cli(*everything("python"))
                self.assertEqual(self.skipped(output), {"LICENSE.txt": "variant_exists"}, output)
                (self.root / name).unlink()

    def test_a_name_that_differs_only_in_the_index_collides(self):
        self.write("Agents.md")
        self.git("add", "--", "Agents.md")
        (self.root / "Agents.md").unlink()
        code, output = self.run_cli()
        self.assertEqual(self.skipped(output), {
            "AGENTS.md": "name_collision", "CLAUDE.md": "agents_md_not_available"})

    def test_a_parent_that_differs_in_case_collides(self):
        (self.root / ".GitHub").mkdir()
        self.write(".GitHub/workflows/tests.yml")
        code, output = self.run_cli(*everything("python"))
        self.assertEqual(self.skipped(output), {WORKFLOW: "name_collision"})

    @unittest.skipUnless(os.name == "posix", "symbolic links")
    def test_links_are_never_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / ".github").symlink_to(outside, target_is_directory=True)
        (self.root / ".gitignore").symlink_to(self.base / "missing")
        (self.root / "AGENTS.md").symlink_to(self.base / "missing-too")
        code, output = self.run_cli(*everything("python"), "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.skipped(output), {
            ".gitignore": "exists", "AGENTS.md": "exists", "CLAUDE.md": "agents_md_not_available",
            WORKFLOW: "parent_is_link"})
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.base / "missing").exists())

    @unittest.skipUnless(os.name == "posix", "symbolic links")
    def test_a_parent_swapped_for_a_link_after_the_plan_is_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        real = scaffold._create

        def swap(root, path, data):
            if path == WORKFLOW:
                (self.root / ".github").symlink_to(outside, target_is_directory=True)
            real(root, path, data)

        with patch.object(scaffold, "_create", swap):
            code, output = self.run_cli(*everything("python"), "--apply")
        self.assertEqual((code, output["state"]), (1, "incomplete"), output)
        self.assertIn(WORKFLOW, output["failed"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_parent_that_is_a_file_is_skipped(self):
        self.write(".github")
        code, output = self.run_cli(*everything("python"))
        self.assertEqual(self.skipped(output), {WORKFLOW: "parent_not_directory"})


class EligibilityTests(ScaffoldCase):
    def test_a_committed_readme_alone_is_eligible(self):
        self.write("README.md")
        self.commit("README.md")
        code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.skipped(output), {"README.md": "exists"})

    def test_an_empty_commit_is_eligible(self):
        self.git("commit", "--allow-empty", "-m", "empty")
        code, output = self.run_cli()
        self.assertEqual((code, output["create"]), (0, COMMON))

    def test_committed_code_is_refused(self):
        self.write("app.py")
        self.commit("app.py")
        self.assert_refused("repository_has_code", "--language", "none", "--apply")

    def test_a_committed_scaffold_name_is_refused(self):
        self.write(".gitignore")
        self.commit(".gitignore")
        self.assert_refused("repository_has_code")

    def test_untracked_and_staged_code_is_refused(self):
        for stage in (False, True):
            with self.subTest(staged=stage):
                self.write("src/app.py")
                if stage:
                    self.git("add", "--", "src/app.py")
                self.assert_refused("repository_has_code", "--language", "none", "--apply")

    def test_code_removed_only_from_the_working_tree_is_refused(self):
        self.write("app.py")
        self.git("add", "--", "app.py")
        (self.root / "app.py").unlink()
        self.assert_refused("repository_has_code")

    def test_ignored_files_do_not_count(self):
        self.write(".gitignore", "local.py\n")
        self.write("local.py")
        code, output = self.run_cli()
        self.assertEqual(code, 0, output)

    def test_a_started_run_with_a_staged_codekb_stays_eligible(self):
        self.write("README.md", "A page.\n")
        self.commit("README.md")
        repo = Repository(self.root)
        with patch("factory.runtime_auth.default_key_path", return_value=self.base / "operator-config" / "runtime-auth.key"):
            factory = Factory(repo, run_tests.FixtureAgents(), None)
            run_id = factory.new_run()
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
        self.assertIn("codekb/graphs/graph.json", self.git("diff", "--cached", "--name-only"))
        code, output = self.run_cli("--language", "none", "--apply")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.skipped(output), {"README.md": "exists"})

    def test_an_unborn_branch_beside_history_is_refused(self):
        self.write("README.md")
        self.commit("README.md")
        self.git("checkout", "--orphan", "other")
        self.git("rm", "-rf", "--quiet", ".")
        self.assert_refused("unborn_branch", "--language", "none", "--apply")

    def test_an_orphan_worktree_is_refused(self):
        self.write("README.md")
        self.commit("README.md")
        other = self.base / "linked"
        self.git("worktree", "add", "--detach", str(other))
        self.git("checkout", "--orphan", "fresh", root=other)
        self.git("rm", "-rf", "--quiet", ".", root=other)
        code, output = self.run_cli("--language", "none", "--apply", repo=other)
        self.assertEqual((code, output["error"]), (1, "unborn_branch"), output)
        self.assertEqual([path.name for path in other.iterdir()], [".git"])

    def test_a_damaged_head_and_a_plain_folder_are_refused(self):
        (self.root / ".git" / "HEAD").write_text("ref: refs/tags/x\n")
        self.assert_refused("corrupt_git_head")
        plain = self.base / "plain"
        plain.mkdir()
        code, output = self.run_cli(repo=plain)
        self.assertEqual((code, output["error"]), (1, "not_a_git_repository"), output)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs bash")
class PythonWorkflowScriptTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        tools = self.base / "tools"
        tools.mkdir()
        (tools / "python").symlink_to(sys.executable)
        self.environment = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                            "PYTHONDONTWRITEBYTECODE": "1"}
        lines = scaffold.templates("python", ci=True)[WORKFLOW].splitlines()
        start = lines.index("      - run: |") + 1
        self.script = "\n".join(line[10:] for line in lines[start:]) + "\n"

    def status(self, files):
        folder = Path(tempfile.mkdtemp(dir=self.base))
        for path, content in files.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is not None:
                target.write_text(content)
        return subprocess.run(["bash", "-e", "-c", self.script], cwd=folder, env=self.environment,
                              capture_output=True).returncode

    def test_the_step_fails_only_for_failing_or_unfound_tests(self):
        case = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, {})\n"
        passing, failing = case.format(1), case.format(2)
        self.assertEqual(self.status({}), 0)
        self.assertEqual(self.status({"app.py": "x = 1\n"}), 0)
        for folder in ("tests/", ""):
            with self.subTest(folder=folder):
                self.assertEqual(self.status({folder + "test_a.py": passing}), 0)
                self.assertNotEqual(self.status({folder + "test_a.py": failing}), 0)
        self.assertEqual(self.status({"tests/keep.txt": "x"}), 0)
        # A test that discovery does not reach must not pass silently.
        self.assertNotEqual(self.status({"tests/keep.txt": "x", "test_a.py": failing}), 0)


class FeatureAgents(run_tests.FixtureAgents):
    """The first feature of a scaffolded repository: two new source files."""

    scoped_source_path = "README.md"

    def __init__(self, edits):
        super().__init__()
        self.edits = edits

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if (stage, role) == ("implement", "worker"):
            response["edits"] = [{"path": path, "content": content} for path, content in self.edits.items()]
        return response, metadata


PYTHON_FEATURE = {
    "price.py": "def total(price, count):\n    return price * count\n",
    "app.py": "from price import total\n\nprint(total(100, 3))\n",
}
NODE_FEATURE = {
    "price.js": "exports.total = (price, count) => price * count;\n",
    "app.js": "const { total } = require('./price');\nconsole.log(total(100, 3));\n",
}


class FirstFeatureTests(ScaffoldCase):
    def setUp(self):
        super().setUp()
        run_tests.FakeDeployment.instances = []
        run_tests.FakeDeployment.checks_pass = True
        for patcher in (
            patch("factory.workflow.preview.deployment", run_tests.FakeDeployment),
            patch("factory.workflow._default_snapshot_root", return_value=self.base / "snapshots"),
            patch("factory.runtime_auth.default_key_path", return_value=self.base / "operator-config" / "runtime-auth.key"),
            patch("factory.workflow.preview.run_residue",
                  return_value={"status": "absent", "active": 0, "expired": 0}),
            patch("factory.workflow.tempfile.gettempdir", return_value=str(self.base)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def scaffolded(self, language):
        """An unborn repository after scaffold and the person's first commit."""
        code, output = self.run_cli(*everything(language), "--apply")
        self.assertEqual(code, 0, output)
        self.commit(*output["created"], message="Start project")
        return Repository(self.root)

    def recipe(self, paths):
        value = run_tests.recipe()
        value["checks"][1]["regression_paths"] = list(paths)
        if (self.root / "package.json").is_file():
            # The starter package.json declares a test command, so the recipe has to answer for it.
            value["repository_test"] = {"waive_reason": "The starter project has no test files yet"}
        return value

    def specified(self, repo, edits, paths):
        fixture = self.base / "issue.json"
        fixture.write_text(json.dumps({
            "number": 1, "title": "Show a total", "body": "Create " + " and ".join(edits) + ".",
            "state": "OPEN", "url": "https://github.com/example/project/issues/1",
            "repository": "example/project",
        }), encoding="utf-8")
        factory = Factory(repo, FeatureAgents(edits), self.recipe(paths))
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#1", fixture)
        factory.triage_issue_intake(run_id)
        for stage in ("requirements", "spec", "implement"):
            factory.run_stage(run_id, stage)
        return factory, run_id

    def change_risk(self, factory, run_id):
        return factory.store.load(run_id)["stages"]["implement"]["artifact"]["change_risk"]

    def test_start_reaches_the_graph_after_the_first_commit(self):
        self.scaffolded("python")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cli.main(["start", "--repo", str(self.root), "--allow-model-data"],
                            factory_factory=lambda repo, agents, recipe: Factory(
                                repo, run_tests.FixtureAgents(), recipe))
        output = json.loads(stdout.getvalue())
        self.assertEqual((code, output["completed_through"], output["paused_at"]), (0, "graph", "requirements"))
        self.assertNotIn("starter_files", output)

    def test_a_python_feature_reaches_preview_with_only_its_own_files_listed(self):
        repo = self.scaffolded("python")
        factory, run_id = self.specified(repo, PYTHON_FEATURE, ["price.py", "app.py"])
        report = self.change_risk(factory, run_id)
        self.assertEqual(report["band"], "medium", report)
        self.assertEqual(report["affected_paths"], ["app.py", "price.py"])
        factory.run_stage(run_id, "preview")
        self.assertEqual(factory.store.load(run_id)["stages"]["preview"]["status"], "passed")

    def test_a_node_feature_needs_every_file_except_documents_and_two_approvals(self):
        repo = self.scaffolded("node")
        paths = [".editorconfig", ".gitattributes", WORKFLOW, ".gitignore", "package.json", "app.js", "price.js"]
        factory, run_id = self.specified(repo, NODE_FEATURE, paths)
        report = self.change_risk(factory, run_id)
        self.assertEqual(report["band"], "high", report)
        self.assertEqual(report["affected_paths"], sorted(paths))
        self.assertIn("authentication_signal", report["reasons"])
        with self.assertRaises(Exception):
            factory.run_stage(run_id, "preview")
        factory.approve_stage(run_id, "implement", rollback_plan=ROLLBACK_PLAN)
        factory.run_stage(run_id, "preview")
        self.assertEqual(factory.store.load(run_id)["stages"]["preview"]["status"], "passed")

    def test_a_node_recipe_without_one_of_those_files_stops_before_preview(self):
        repo = self.scaffolded("node")
        paths = [".editorconfig", ".gitattributes", WORKFLOW, ".gitignore", "app.js", "price.js"]
        factory, run_id = self.specified(repo, NODE_FEATURE, paths)
        factory.approve_stage(run_id, "implement", rollback_plan=ROLLBACK_PLAN)
        with self.assertRaises(Exception):
            factory.run_stage(run_id, "preview")
        self.assertEqual(run_tests.FakeDeployment.instances, [])


if __name__ == "__main__":
    unittest.main()
