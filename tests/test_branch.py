import os
import json
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import factory.branch as branch_module
import factory.self_host as self_host_module
from factory.branch import (
    BranchError,
    create_review_branch,
    export_snapshot,
    validate_edits,
)
from factory.sources import Repository
from factory.self_host import SelfHostError, issue_digest, load_grant, runner_sha256


def isolate_git_environment(case, root):
    """Keep every Git subprocess, including factory calls, inside the fixture."""
    template = root / "empty-git-template"
    template.mkdir()
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("GIT_")}
    environment.update({
        "HOME": str(root), "USERPROFILE": str(root),
        "XDG_CONFIG_HOME": str(root / "config"),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_TEMPLATE_DIR": str(template),
    })
    isolation = patch.dict(os.environ, environment, clear=True)
    isolation.start()
    case.addCleanup(isolation.stop)
    return template


class BranchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_root = Path(self.temporary.name)
        template = isolate_git_environment(self, self.temp_root)
        self.root = self.temp_root / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "--local", "core.hooksPath", str(template))
        self.git("config", "user.email", "codex-tests@example.invalid")
        self.git("config", "user.name", "Codex Tests")
        self.write("README.md", "base README\n")
        self.write("app.py", "value = 'base'\n")
        self.git("add", "README.md", "app.py")
        self.git("commit", "-m", "initial")
        self.repo = Repository(self.root)
        self.base = self.repo.revision

    def git(self, *args, input_bytes=None, check=True):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=check,
        )

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "strict").strip()

    @unittest.skipUnless(os.name == "posix", "synthetic Git hook requires POSIX")
    def test_fixture_setups_reject_foreign_git_state(self):
        from test_business_workflow import BusinessWorkflowTests
        from test_workflow import WorkflowTests

        foreign_index = self.root / ".git" / "index"
        index_before = foreign_index.read_bytes()
        config = self.temp_root / "foreign.gitconfig"
        template = self.temp_root / "foreign-template"
        hooks = template / "hooks"
        hooks.mkdir(parents=True)
        marker = self.temp_root / "foreign-hook-called"
        hook = hooks / "pre-commit"
        hook.write_text(f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\n", encoding="utf-8")
        hook.chmod(0o755)
        self.git("config", "--file", str(config), "core.hooksPath", str(hooks))
        config_before = config.read_bytes()
        poison = {
            "GIT_DIR": str(self.root / ".git"), "GIT_WORK_TREE": str(self.root),
            "GIT_INDEX_FILE": str(foreign_index), "GIT_CONFIG_GLOBAL": str(config),
            "GIT_TEMPLATE_DIR": str(template), "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Foreign Identity",
            "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": str(hooks),
        }
        for fixture_type in (BranchTests, WorkflowTests, BusinessWorkflowTests):
            with self.subTest(fixture=fixture_type.__name__), patch.dict(os.environ, poison):
                fixture = fixture_type("setUp")
                try:
                    fixture.setUp()
                    self.assertNotIn("GIT_DIR", os.environ)
                    self.assertNotIn("GIT_INDEX_FILE", os.environ)
                    self.assertNotIn("GIT_CONFIG_COUNT", os.environ)
                    repo = fixture.repo
                    result = create_review_branch(repo, repo.revision, "2" * 32, [])
                    self.assertEqual(result["revision"], repo.revision)
                finally:
                    fixture.doCleanups()
            self.assertEqual(foreign_index.read_bytes(), index_before)
            self.assertEqual(config.read_bytes(), config_before)
            self.assertFalse(marker.exists(), "foreign Git hook was invoked")

    def write(self, relative_path, content):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def issue(self):
        return {
            "number": 12,
            "title": "Keep the checkout flow scoped",
            "body": "Replace only the requested checkout behavior.",
            "url": "https://github.com/example/project/issues/12",
            "state": "open",
        }

    def grant_payload(self, paths, **overrides):
        common = Path(self.git_text("rev-parse", "--git-common-dir"))
        if not common.is_absolute():
            common = self.root / common
        payload = {
            "schema_version": 1,
            "repo_root": str(self.root.resolve()),
            "git_common_dir": str(common.resolve()),
            "base_revision": self.base,
            "issue": "example/project#12",
            "issue_sha256": issue_digest(self.issue(), self.base),
            "paths": list(paths),
            "runner_sha256": runner_sha256(),
            "recipe_sha256": "4" * 64,
            "image_id": "sha256:" + "5" * 64,
        }
        payload.update(overrides)
        return payload

    def write_grant(self, paths, *, name="grant.json", **overrides):
        grant_path = self.temp_root.resolve() / name
        grant_path.write_text(
            json.dumps(self.grant_payload(paths, **overrides), sort_keys=True),
            encoding="utf-8",
        )
        os.chmod(grant_path, 0o600)
        return grant_path

    def test_pinned_parent_exact_approved_bytes_and_checkout_preservation(self):
        # Move HEAD after Repository captured its immutable base revision.
        self.write("README.md", "new main commit\n")
        self.git("add", "README.md")
        self.git("commit", "-m", "move main")
        moved_head = self.git_text("rev-parse", "HEAD")

        # Leave both staged and unstaged state in the caller's checkout.
        self.write("README.md", "unstaged worktree content\n")
        self.write("staged-only.txt", "staged content\n")
        self.git("add", "staged-only.txt")
        self.write("untracked.txt", "untracked content\n")
        old_index_tree = self.git_text("write-tree")
        old_status = self.git("status", "--porcelain=v1", "-z").stdout
        old_head = self.git_text("rev-parse", "HEAD")

        approved = "value = 'approved exact bytes'\n"
        edits = [
            {"path": "app.py", "content": approved},
            {"path": "src/new.py", "content": "print('new')\n"},
        ]
        result = create_review_branch(self.repo, self.base, "a" * 32, edits)

        self.assertEqual(result["revision"], self.base)
        self.assertEqual(self.git_text("rev-parse", f"refs/heads/{result['branch']}^"), self.base)
        self.assertEqual(self.git_text("rev-parse", "HEAD"), moved_head)
        self.assertEqual(self.git_text("write-tree"), old_index_tree)
        self.assertEqual(self.git("status", "--porcelain=v1", "-z").stdout, old_status)
        self.assertEqual(self.git_text("rev-parse", "HEAD"), old_head)
        self.assertEqual(
            self.git("show", f"{result['branch']}:app.py").stdout.decode("utf-8"), approved
        )
        self.assertEqual(
            self.git("show", f"{result['branch']}:src/new.py").stdout.decode("utf-8"),
            "print('new')\n",
        )

        export_parent = self.temp_root / "private-parent"
        export_parent.mkdir(mode=0o700)
        destination = export_parent / "snapshot"
        exported = export_snapshot(self.repo, result, destination)
        self.assertEqual(exported, destination.resolve())
        self.assertEqual((exported / "app.py").read_text(encoding="utf-8"), approved)
        self.assertEqual((exported / "src/new.py").read_text(encoding="utf-8"), "print('new')\n")
        self.assertFalse((exported / ".git").exists())
        self.assertEqual(os.stat(exported / "app.py").st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(exported).st_mode & 0o777, 0o755)

    def test_review_commit_uses_the_new_name_and_an_older_review_branch_stays_valid(self):
        edits = [{"path": "app.py", "content": "value = 'renamed'\n"}]
        result = create_review_branch(self.repo, self.base, "b" * 32, edits)
        self.assertEqual(
            self.git_text("log", "-1", "--format=%an <%ae> %cn %s", result["branch"]),
            f"Factory <factory@localhost> Factory {'Factory review ' + 'b' * 32}",
        )
        # A branch that an earlier release committed under the old name is used as it is.
        tree = self.git_text("rev-parse", f"{result['branch']}^{{tree}}")
        older = self.git_text("commit-tree", tree, "-p", self.base, "-m", "Dark Factory review " + "b" * 32)
        self.git("update-ref", f"refs/heads/{result['branch']}", older)
        again = create_review_branch(self.repo, self.base, "b" * 32, edits)
        self.assertEqual(self.git_text("rev-parse", again["branch"]), older)

    def test_recreated_review_commit_is_identical_and_dated_from_its_base(self):
        edits = [{"path": "app.py", "content": "value = 'same'\n"}]
        first = create_review_branch(self.repo, self.base, "c" * 32, edits)
        self.assertEqual(
            self.git_text("log", "-1", "--format=%at %ct", first["commit"]),
            " ".join([self.git_text("log", "-1", "--format=%ct", self.base)] * 2),
        )
        self.git("update-ref", "-d", f"refs/heads/{first['branch']}")
        real_time = time.time
        with patch("time.time", lambda: real_time() + 3_600):
            again = create_review_branch(self.repo, self.base, "c" * 32, edits)
        self.assertEqual(again["commit"], first["commit"])

    def test_validate_rejects_unsafe_paths_control_paths_modes_and_case_collisions(self):
        bad_paths = (
            "../escape.py",
            ".git/config",
            "AGENTS.md",
            ".github/workflows/publish.yml",
            "CON.txt",
            "trailing.",
        )
        for path in bad_paths:
            with self.subTest(path=path), self.assertRaises(BranchError):
                validate_edits(self.repo, self.base, [{"path": path, "content": "x"}])
        with self.assertRaises(BranchError):
            validate_edits(
                self.repo,
                self.base,
                [{"path": "app.py", "content": "x", "mode": "120000"}],
            )
        with self.assertRaises(BranchError):
            validate_edits(self.repo, self.base, [{"path": "readme.md", "content": "case collision"}])

    def test_control_and_sensitive_paths_are_rejected_at_validation_and_branch_creation(self):
        denied_paths = (
            ".claude/settings.json",
            ".claude/agents/helper.md",
            ".claude/commands/review.md",
            ".agents/skills/helper.md",
            ".CLAUDE/settings.json",
            "CLAUDE.md",
            "CLAUDE.local.md",
            ".mcp.json",
            ".cursor/rules/review.mdc",
            ".vscode/tasks.json",
            ".github/copilot-instructions.md",
            ".github/CODEOWNERS",
            ".gitattributes",
            ".gitmodules",
            ".git/config",
            "GIT~1/hooks/pre-commit",
            "CLAUDE~1/settings.json",
            ".envrc",
            ".env",
        )
        for index, path in enumerate(denied_paths):
            edit = [{"path": path, "content": "candidate\n"}]
            with self.subTest(path=path):
                with self.assertRaises(BranchError):
                    validate_edits(self.repo, self.base, edit)
                with self.assertRaises(BranchError):
                    create_review_branch(self.repo, self.base, f"{index + 1:032x}", edit)

        self.assertEqual(
            validate_edits(self.repo, self.base, [{"path": ".gitignore", "content": "*.tmp\n"}])[0]["path"],
            ".gitignore",
        )
        self.assertEqual(
            validate_edits(self.repo, self.base, [{"path": "src/app.py", "content": "value = 1\n"}])[0]["path"],
            "src/app.py",
        )
        for template in (".env.example", ".env.sample", ".env.template"):
            with self.subTest(template=template):
                self.assertFalse(branch_module.sources._is_sensitive_path(template))
                secret_assignment = "TO" + "KEN=" + '"AbC123-_secret_value"'
                self.assertTrue(
                    branch_module.sources._contains_obvious_secret(secret_assignment)
                )

        with self.assertRaises(BranchError):
            key_name = "API_" + "KEY"
            secret_value = "AbC123" + "-_secret_value"
            validate_edits(
                self.repo,
                self.base,
                [{"path": ".env.example", "content": key_name + '="' + secret_value + '"\n'}],
            )

    def test_git_index_warning_and_silent_tree_drop_fail_before_ref_publication(self):
        grant = load_grant(self.write_grant(["README.md"], name="tree-check-grant.json"), self.repo)
        modes = ((None, "a" * 32), (grant, "b" * 32))
        for self_host, run_id in modes:
            with self.subTest(mode="scoped" if self_host else "ordinary"):
                edit_path = "README.md" if self_host is not None else "app.py"
                base_head = self.git_text("rev-parse", "HEAD")
                index_tree = self.git_text("write-tree")
                ref = f"refs/heads/factory/{run_id}"
                real_git = branch_module._git

                def warn_update(repo, *args, **kwargs):
                    if args and args[0] == "update-index":
                        return subprocess.CompletedProcess(args, 0, b"", b"Ignoring path (synthetic warning)")
                    return real_git(repo, *args, **kwargs)

                with patch.object(branch_module, "_git", side_effect=warn_update):
                    with self.assertRaises(BranchError) as caught:
                        create_review_branch(
                            self.repo,
                            self.base,
                            run_id,
                            [{"path": edit_path, "content": "value = 'changed'\n"}],
                            self_host=self_host,
                        )
                self.assertEqual(caught.exception.reason_code, "git_index_rejected")
                self.assertEqual(self.git_text("rev-parse", "HEAD"), base_head)
                self.assertEqual(self.git_text("write-tree"), index_tree)
                self.assertNotEqual(self.git("show-ref", "--verify", "--hash", ref, check=False).returncode, 0)

                real_entries = branch_module._tree_entries
                calls = 0

                def drop_written_path(repo, revision):
                    nonlocal calls
                    entries = real_entries(repo, revision)
                    calls += 1
                    if calls == 2:
                        entries.pop(edit_path, None)
                    return entries

                run_id = ("c" if self_host is None else "d") * 32
                ref = f"refs/heads/factory/{run_id}"
                with patch.object(branch_module, "_tree_entries", side_effect=drop_written_path):
                    with self.assertRaises(BranchError) as caught:
                        create_review_branch(
                            self.repo,
                            self.base,
                            run_id,
                            [{"path": edit_path, "content": "value = 'changed again'\n"}],
                            self_host=self_host,
                        )
                self.assertEqual(caught.exception.reason_code, "git_tree_mismatch")
                self.assertEqual(self.git_text("rev-parse", "HEAD"), base_head)
                self.assertEqual(self.git_text("write-tree"), index_tree)
                self.assertNotEqual(self.git("show-ref", "--verify", "--hash", ref, check=False).returncode, 0)

    def test_edit_target_must_be_regular_and_delete_must_exist(self):
        self.write("link.txt", "target\n")
        (self.root / "symlink.txt").symlink_to("link.txt")
        self.git("add", "link.txt", "symlink.txt")
        self.git("commit", "-m", "add symlink")
        repository = Repository(self.root)
        with self.assertRaises(BranchError):
            validate_edits(
                repository,
                repository.revision,
                [{"path": "symlink.txt", "content": "replace"}],
            )
        with self.assertRaises(BranchError):
            validate_edits(
                repository,
                repository.revision,
                [{"path": "missing.txt", "content": None}],
            )

    def test_branch_name_collision_and_existing_wrong_branch_fail_closed(self):
        run_id = "b" * 32
        wrong_ref = f"refs/heads/factory/{run_id}"
        self.git("update-ref", wrong_ref, self.base)
        with self.assertRaisesRegex(BranchError, "different parent or tree"):
            create_review_branch(
                self.repo,
                self.base,
                run_id,
                [{"path": "app.py", "content": "changed\n"}],
            )
        self.assertEqual(self.git_text("rev-parse", wrong_ref), self.base)

        case_id = "c" * 32
        self.git("update-ref", f"refs/heads/Factory/{case_id}", self.base)
        # On a case-insensitive filesystem Git exposes the variant under the
        # canonical ref spelling; fail closed if that ref has the wrong tree.
        with self.assertRaises(BranchError):
            create_review_branch(self.repo, self.base, case_id, [])
        self.assertEqual(self.git_text("rev-parse", f"refs/heads/Factory/{case_id}"), self.base)

    def test_retry_reuses_branch_with_matching_parent_and_tree(self):
        run_id = "d" * 32
        content = "value = 'same snapshot'\n"
        self.write("app.py", content)
        self.git("add", "app.py")
        self.git("commit", "-m", "preinstalled expected review commit")
        expected_commit = self.git_text("rev-parse", "HEAD")
        self.git("update-ref", f"refs/heads/factory/{run_id}", expected_commit)

        result = create_review_branch(
            self.repo,
            self.base,
            run_id,
            [{"path": "app.py", "content": content}],
        )
        self.assertEqual(result["commit"], expected_commit)
        self.assertEqual(result["revision"], self.base)

    def test_export_requires_new_destination_and_verified_branch_result(self):
        result = create_review_branch(
            self.repo,
            self.base,
            "e" * 32,
            [{"path": "app.py", "content": "safe\n"}],
        )
        export_parent = self.temp_root / "exports"
        export_parent.mkdir()
        existing = export_parent / "exists"
        existing.mkdir()
        with self.assertRaisesRegex(BranchError, "must not already exist"):
            export_snapshot(self.repo, result, existing)
        changed = dict(result, tree="0" * len(result["tree"]))
        with self.assertRaisesRegex(BranchError, "does not match"):
            export_snapshot(self.repo, changed, export_parent / "forged")

    def test_export_accepts_the_complete_tracked_checkout_tree(self):
        checkout_root = Path(__file__).resolve().parents[1]
        fixture_root = self.temp_root / "tracked-self"
        fixture_root.mkdir()
        listing = subprocess.run(
            ["git", "-C", str(checkout_root), "ls-files", "--stage", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
        tracked_paths = []
        for record in listing.split(b"\0"):
            if not record:
                continue
            metadata, separator, raw_path = record.partition(b"\t")
            self.assertTrue(separator)
            mode, _object_id, stage = metadata.decode("ascii").split()
            self.assertEqual(stage, "0")
            self.assertIn(mode, {"100644", "100755"})
            relative = raw_path.decode("utf-8", "strict")
            source = checkout_root / relative
            self.assertTrue(source.is_file())
            self.assertFalse(source.is_symlink())
            destination = fixture_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
            os.chmod(destination, 0o755 if mode == "100755" else 0o644)
            tracked_paths.append(relative)

        def fixture_git(*args):
            return subprocess.run(
                ["git", "-C", str(fixture_root), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )

        fixture_git("init", "--initial-branch=main")
        fixture_git("config", "user.email", "codex-tests@example.invalid")
        fixture_git("config", "user.name", "Codex Tests")
        fixture_git("add", "--all")
        fixture_git("commit", "-m", "tracked checkout snapshot")
        repository = Repository(fixture_root)
        result = create_review_branch(repository, repository.revision, "1" * 32, [])

        exported = export_snapshot(repository, result, self.temp_root / "tracked-export")
        exported_paths = sorted(
            path.relative_to(exported).as_posix()
            for path in exported.rglob("*")
            if path.is_file()
        )
        self.assertEqual(exported_paths, sorted(tracked_paths))
        for relative in tracked_paths:
            self.assertEqual((exported / relative).read_bytes(), (fixture_root / relative).read_bytes())

    def test_branch_validation_rejects_secret_content_on_arbitrary_paths(self):
        positive_contents = (
            "-----BEGIN " "PRIVATE KEY-----\n",
            "pass" "word = " '"synthetic-secret-value"\n',
        )
        for index, content in enumerate(positive_contents):
            with self.subTest(index=index):
                with self.assertRaisesRegex(BranchError, "secret pattern"):
                    create_review_branch(
                        self.repo,
                        self.base,
                        f"{index + 1:032x}",
                        [{"path": f"docs/example-{index}.txt", "content": content}],
                    )

    def test_issue259_branch_validation_checks_token_named_source_more_strictly(self):
        content = "const apiToken = " '"synthetic-value-123";\n'
        with self.assertRaisesRegex(BranchError, "secret pattern"):
            create_review_branch(self.repo, self.base, "a" * 32, [{"path": "src/token.ts", "content": content}])
        create_review_branch(self.repo, self.base, "b" * 32, [{"path": "src/session.ts", "content": content}])

    def test_oversized_snapshot_is_rejected_before_blob_contents_are_read(self):
        result = create_review_branch(
            self.repo,
            self.base,
            "f" * 32,
            [{"path": "app.py", "content": "a blob larger than the patched cap\n"}],
        )
        export_parent = self.temp_root / "bounded-export"
        export_parent.mkdir()
        real_git = branch_module._git
        with (
            patch.object(branch_module, "MAX_SNAPSHOT_TOTAL_BYTES", 1),
            patch.object(branch_module, "_git", wraps=real_git) as git_call,
        ):
            with self.assertRaisesRegex(BranchError, "total byte limit"):
                export_snapshot(self.repo, result, export_parent / "snapshot")

        blob_reads = [
            call
            for call in git_call.call_args_list
            if call.args[1:3] == ("cat-file", "blob")
        ]
        self.assertEqual(blob_reads, [])

    def test_snapshot_capacity_does_not_bypass_sensitive_path_and_content_checks(self):
        # Capacity is based on the whole tree. Even a small tree must still
        # pass the existing path and content checks before export.
        for name, content, message in (
            (".env", "ordinary fixture content\n", "sensitive-looking path"),
            ("notes.txt", "pass" + 'word = "synthetic-secret-value"\n', "secret pattern"),
        ):
            with self.subTest(name=name):
                self.write(name, content)
                self.git("add", "--", name)
                self.git("commit", "-m", "unsafe synthetic fixture")
                revision = self.git_text("rev-parse", "HEAD")
                self.assertEqual(branch_module.check_snapshot_capacity(self.repo, revision)["total_files"], 3)
                destination = self.temp_root / "unsafe-export"
                with self.assertRaisesRegex(BranchError, message):
                    branch_module.export_revision_snapshot(self.repo, revision, destination)
                self.assertFalse(destination.exists())
                self.git("rm", "--", name)
                self.git("commit", "-m", "remove synthetic fixture")

    def test_preview_can_export_a_candidate_that_reduces_an_oversized_base(self):
        # A direct preview may shrink a legacy base into the byte limit.
        with patch.object(branch_module, "MAX_SNAPSHOT_TOTAL_BYTES", 20):
            with self.assertRaises(branch_module.SnapshotCapacityError):
                branch_module.check_snapshot_capacity(self.repo, self.base)
            branch_module.check_snapshot_file_count(self.repo, self.base)
            candidate = create_review_branch(
                self.repo, self.base, "e" * 32,
                [{"path": "app.py", "content": "x\n"}], snapshot_preflight=True,
            )
            exported = export_snapshot(self.repo, candidate, self.temp_root / "smaller-snapshot")
        self.assertEqual((exported / "app.py").read_bytes(), b"x\n")
        self.assertEqual((exported / "README.md").read_bytes(), b"base README\n")

    def test_external_grant_is_pinned_and_rejects_stale_paths_and_unsafe_files(self):
        grant_path = self.write_grant(["README.md"])
        grant = load_grant(grant_path, self.repo)
        self.assertEqual(grant.base_revision, self.base)
        self.assertEqual(grant.paths, ("README.md",))
        self.assertEqual(set(grant.record()), {
            "schema_version", "repo_sha256", "grant_sha256", "base_revision", "issue",
            "issue_sha256", "paths", "runner_sha256", "recipe_sha256", "image_id",
        })
        self.assertNotIn("repo_root", grant.record())
        self.assertNotIn("git_common_dir", grant.record())
        denied_path = self.write_grant(
            ["plugins/factory/factory/self_host.py"], name="denied-control.json"
        )
        with self.assertRaisesRegex(SelfHostError, "hard-denied"):
            load_grant(denied_path, self.repo)

        for index, (paths, message) in enumerate(
            (
                (["README.md", "readme.md"], "case or Unicode-normalization collision"),
                (["docs/caf\u00e9.md", "docs/cafe\u0301.md"], "case or Unicode-normalization collision"),
                (["docs/self-hosting.md", "docs/self-hosting.md/child.md"], "file/directory collision"),
            )
        ):
            with (
                self.subTest(paths=paths),
                patch.object(self_host_module, "_validate_path", side_effect=lambda path: path),
                self.assertRaisesRegex(SelfHostError, message),
            ):
                self_host_module._paths(paths)

        for name, overrides in (
            ("stale.json", {"base_revision": "f" * 40}),
            ("wrong-root.json", {"repo_root": str(self.temp_root.resolve())}),
            ("wrong-runner.json", {"runner_sha256": "9" * 64}),
            ("float-version.json", {"schema_version": 1.0}),
        ):
            bad_path = self.write_grant(["README.md"], name=name, **overrides)
            with self.subTest(name=name), self.assertRaises(SelfHostError):
                load_grant(bad_path, self.repo)

        writable = self.write_grant(["README.md"], name="writable.json")
        os.chmod(writable, 0o666)
        with self.assertRaisesRegex(SelfHostError, "caller-owned"):
            load_grant(writable, self.repo)

        symlink = self.temp_root / "grant-link.json"
        symlink.symlink_to(grant_path)
        with self.assertRaises(SelfHostError):
            load_grant(symlink, self.repo)

        race = self.write_grant(["README.md"], name="race.json")
        replacement = self.write_grant(["README.md"], name="replacement.json")
        real_open = os.open

        def replace_before_open(path, flags, *args, **kwargs):
            if Path(path) == race:
                os.replace(replacement, race)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(self_host_module.os, "open", side_effect=replace_before_open):
            with self.assertRaisesRegex(SelfHostError, "changed between"):
                load_grant(race, self.repo)

        inside = self.root.resolve() / "inside-grant.json"
        inside.write_text(grant_path.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(inside, 0o600)
        with self.assertRaisesRegex(SelfHostError, "outside"):
            load_grant(inside, self.repo)

        self.write("moved.txt", "advance head\n")
        self.git("add", "moved.txt")
        self.git("commit", "-m", "move live head")
        with self.assertRaisesRegex(SelfHostError, "Live repository HEAD"):
            grant.check(self.repo, self.base)

    def test_grant_rejects_runner_loaded_from_inside_target_repository(self):
        target_root = Path(__file__).resolve().parents[1]
        target_repo = Repository(target_root)
        common = subprocess.run(
            ["git", "-C", str(target_root), "rev-parse", "--git-common-dir"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "strict").strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = target_root / common_path
        payload = {
            "schema_version": 1,
            "repo_root": str(target_root),
            "git_common_dir": str(common_path.resolve()),
            "base_revision": target_repo.revision,
            "issue": "example/project#12",
            "issue_sha256": issue_digest(self.issue(), target_repo.revision),
            "paths": ["README.md"],
            "runner_sha256": runner_sha256(),
            "recipe_sha256": "4" * 64,
            "image_id": "sha256:" + "5" * 64,
        }
        grant_path = self.temp_root.resolve() / "target-runner-grant.json"
        grant_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.chmod(grant_path, 0o600)
        with self.assertRaisesRegex(SelfHostError, "outside"):
            load_grant(grant_path, target_repo)

    def test_scoped_edit_allowlist_and_branch_recheck_are_exact(self):
        self.write("plugins/factory/factory/state.py", "base module = True\n")
        self.git("add", "plugins/factory/factory/state.py")
        self.git("commit", "-m", "add protected module fixture")
        self.repo = Repository(self.root)
        self.base = self.repo.revision
        grant = load_grant(
            self.write_grant(
                ["README.md", "docs/self-hosting.md", "plugins/factory/factory/state.py"],
                name="scoped.json",
            ),
            self.repo,
        )
        edits = [
            {"path": "README.md", "content": "scoped approved\n"},
            {"path": "plugins/factory/factory/state.py", "content": "scoped module = True\n"},
            {"path": "docs/self-hosting.md", "content": "ordinary exact new file\n"},
        ]
        normalized = validate_edits(self.repo, self.base, edits, self_host=grant)
        digest = branch_module.scoped_delta_digest(normalized)
        result = create_review_branch(self.repo, self.base, "8" * 32, edits, self_host=grant)
        self.assertEqual(result["delta_sha256"], digest)
        checked = branch_module.check_scoped_branch(
            self.repo, self.base, "8" * 32, result, edits, grant
        )
        self.assertEqual(checked["delta_sha256"], digest)

        context = branch_module.scoped_source_context(
            self.repo, self.base, grant, max_bytes=100_000
        )
        self.assertEqual([item["path"] for item in context], list(grant.paths))
        absent = next(item for item in context if item["path"] == "docs/self-hosting.md")
        self.assertEqual((absent["blob"], absent["content"]), (None, None))
        with self.assertRaisesRegex(BranchError, "max_bytes"):
            branch_module.scoped_source_context(self.repo, self.base, grant, max_bytes=1)

        export_root = self.temp_root / "scoped-export-parent"
        export_root.mkdir()
        exported = export_snapshot(
            self.repo,
            result,
            export_root / "snapshot",
            self_host=grant,
            expected_edits=edits,
        )
        self.assertEqual(
            (exported / "docs/self-hosting.md").read_text(encoding="utf-8"),
            "ordinary exact new file\n",
        )

        tampered = dict(result, delta_sha256="0" * 64)
        with self.assertRaisesRegex(BranchError, "delta digest"):
            branch_module.check_scoped_branch(self.repo, self.base, "8" * 32, tampered, edits, grant)
        with self.assertRaises(BranchError):
            branch_module.check_scoped_branch(self.repo, self.base, "9" * 32, result, edits, grant)

        for denied in (
            "AGENTS.md",
            ".gitignore",
            ".github/settings.yml",
            "plugins/factory/factory/self_host.py",
            "plugins/factory/skills/stage/SKILL.md",
            "plugins/factory/launcher/factory",
        ):
            with self.subTest(denied=denied), self.assertRaises(BranchError):
                validate_edits(
                    self.repo,
                    self.base,
                    [{"path": denied, "content": "forbidden\n"}],
                    self_host=grant,
                )
        with self.assertRaisesRegex(BranchError, "no-op"):
            validate_edits(
                self.repo,
                self.base,
                [{"path": "README.md", "content": "base README\n"}],
                self_host=grant,
            )
        with self.assertRaisesRegex(BranchError, "no-op"):
            validate_edits(
                self.repo,
                self.base,
                [
                    {"path": "README.md", "content": "base README\n"},
                    {"path": "docs/self-hosting.md", "content": "effective change\n"},
                ],
                self_host=grant,
            )
        with self.assertRaisesRegex(BranchError, "cannot delete"):
            validate_edits(
                self.repo,
                self.base,
                [{"path": "plugins/factory/factory/state.py", "content": None}],
                self_host=grant,
            )


if __name__ == "__main__":
    unittest.main()
