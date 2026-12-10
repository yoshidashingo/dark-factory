import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import factory.branch as branch_module
from factory.branch import (
    BranchError,
    create_review_branch,
    export_snapshot,
    validate_edits,
)
from factory.sources import Repository


class BranchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_root = Path(self.temporary.name)
        self.root = self.temp_root / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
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

    def write(self, relative_path, content):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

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
        with self.assertRaisesRegex(BranchError, "different parent or tree"):
            create_review_branch(self.repo, self.base, case_id, [])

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

    def test_export_rejects_secret_content_on_arbitrary_paths(self):
        positive_contents = (
            "-----BEGIN " "PRIVATE KEY-----\n",
            "pass" "word = " '"synthetic-secret-value"\n',
        )
        for index, content in enumerate(positive_contents):
            with self.subTest(index=index):
                result = create_review_branch(
                    self.repo,
                    self.base,
                    f"{index + 1:032x}",
                    [{"path": f"docs/example-{index}.txt", "content": content}],
                )
                with self.assertRaisesRegex(BranchError, "secret pattern"):
                    export_snapshot(
                        self.repo,
                        result,
                        self.temp_root / f"secret-export-{index}",
                    )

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


if __name__ == "__main__":
    unittest.main()
