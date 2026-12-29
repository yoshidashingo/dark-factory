"""Storage below codekb/ in the target repository, and the move from the old layout."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, codekb_draft, knowledge, sources, storage
from factory.sources import Repository
from factory.state import Store

GRAPH = "codekb/graphs/graph.json"
OLD_GRAPH = ".dark-factory/graphs/graph.json"


class StorageCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "app"
        self.root.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.write("README.md", "app\n")
        self.git("add", "README.md")
        self.git("commit", "-qm", "init")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.root), *args], check=True,
                              capture_output=True, text=True).stdout

    def write(self, relative, text, root=None):
        path = (root or self.root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def refused(self, reason, function, *args):
        with self.assertRaises(storage.StorageError) as caught:
            function(*args)
        self.assertEqual(caught.exception.reason_code, reason)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, json.loads(out.getvalue() or err.getvalue())


class LayoutTests(StorageCase):
    def test_state_is_private_and_survives_clean_stash_and_checkout(self):
        repo = Repository(self.root)
        run_id = Store(repo.state_dir).create(repo.revision)
        self.assertEqual(repo.state_dir, self.root / "codekb/state/.git")
        self.assertFalse((self.root / ".dark-factory").exists())
        self.assertFalse((self.root / ".git/dark-factory").exists())
        for name in ("HEAD", "objects", "refs"):
            self.assertFalse((repo.state_dir / name).exists())
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.write("untracked.txt", "x")
        self.git("stash", "push", "-u", "-q")
        self.git("stash", "pop", "-q")
        self.git("clean", "-fdq")
        self.git("checkout", "-qb", "other")
        self.git("reset", "-q", "--hard")
        self.assertEqual(Store(Repository(self.root).state_dir).load(run_id)["run_id"], run_id)

    def test_linked_worktrees_share_the_records_of_the_main_worktree(self):
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", str(linked), "-b", "linked")
        repo = Repository(linked)
        run_id = Store(repo.state_dir).create(repo.revision)
        self.assertEqual(repo.state_dir, self.root / "codekb/state/.git")
        self.assertEqual(Store(Repository(self.root).state_dir).load(run_id)["run_id"], run_id)
        self.assertFalse((linked / "codekb").exists())
        self.assertEqual(storage.worktree_name(repo), "linked")
        self.assertEqual(storage.worktree_name(Repository(self.root)), "_main")
        named = self.base / "_main"
        self.git("worktree", "add", "-q", str(named), "-b", "named")
        self.assertEqual(storage.worktree_name(Repository(named)), "__main")

    def test_a_draft_is_found_from_every_worktree_and_checked(self):
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", str(linked), "-b", "linked")
        record = {"id": "a" * 32, "value": 1}
        codekb_draft._write_draft(Repository(linked), record)
        path = self.root / f"codekb/drafts/linked/{'a' * 32}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(codekb_draft._read_draft(Repository(self.root), "a" * 32), record)
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        path.write_bytes(codekb_draft._json({**record, "value": 2}))
        with self.assertRaises(codekb_draft.CodeKBError) as caught:
            codekb_draft._read_draft(Repository(self.root), "a" * 32)
        self.assertEqual(caught.exception.reason_code, "draft_changed")

    def test_stray_files_in_the_drafts_folder_do_not_hide_drafts(self):
        record = {"id": "a" * 32}
        codekb_draft._write_draft(Repository(self.root), record)
        for name in (".DS_Store", ".ignore-0123abcd", "notes"):
            self.write(f"codekb/drafts/{name}", "x")
        self.assertEqual(codekb_draft._read_draft(Repository(self.root), "a" * 32), record)
        self.assertIsNone(codekb_draft._read_draft(Repository(self.root), "d" * 32))

    def test_tracked_private_files_other_content_and_links_stop(self):
        self.write("codekb/state/forged.json", "{}")
        self.git("add", "-f", "codekb/state/forged.json")
        self.refused("private_storage_tracked", lambda: Repository(self.root).state_dir)
        self.git("rm", "-qf", "codekb/state/forged.json")
        self.write("codekb/notes.txt", "mine")
        self.refused("storage_unexpected_content", lambda: Repository(self.root).state_dir)
        self.assertEqual((self.root / "codekb/notes.txt").read_text(), "mine")
        shutil.rmtree(self.root / "codekb")
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "codekb").symlink_to(outside)
        self.refused("private_storage_unsafe", lambda: Repository(self.root).state_dir)
        self.assertEqual(list(outside.iterdir()), [])

    def test_submodule_separate_git_dir_and_bare(self):
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.root), "sub")
        sub = Repository(self.root / "sub")
        self.assertEqual(sub.state_dir, self.root / "sub/codekb/state/.git")

        separate = self.base / "separate"
        self.git("clone", "-q", "--separate-git-dir", str(self.base / "separate.git"),
                 str(self.root), str(separate), cwd=self.base)
        self.assertEqual(Repository(separate).state_dir, separate / "codekb/state/.git")
        linked = self.base / "separate-linked"
        self.git("worktree", "add", "-q", str(linked), "-b", "x", cwd=separate)
        self.refused("main_worktree_unknown", lambda: Repository(linked).state_dir)
        self.git("config", "core.worktree", "../separate", cwd=separate)
        self.assertEqual(Repository(linked).state_dir, separate / "codekb/state/.git")

        bare = self.base / "bare.git"
        self.git("clone", "-q", "--bare", str(self.root), str(bare), cwd=self.base)
        tree = self.base / "bare-linked"
        self.git("worktree", "add", "-q", str(tree), "-b", "y", cwd=bare)
        self.refused("main_worktree_unknown", lambda: Repository(tree).state_dir)

    def test_a_commit_holds_an_old_artifact_at_its_old_path(self):
        self.write(OLD_GRAPH, "{}\n")
        self.git("add", OLD_GRAPH)
        self.git("commit", "-qm", "old")
        self.assertEqual(knowledge.read_committed_asset(Repository(self.root), GRAPH), b"{}\n")


class MigrationTests(StorageCase):
    def old_layout(self, root=None):
        """Records and artifacts as version 0.17.0 left them."""
        root = root or self.root
        private = self.root / ".git/dark-factory"
        store = Store(private)
        run_id = store.create(Repository(self.root).revision)
        for folder in ("codekb", "codekb/drafts", "codekb/approvals"):
            (private / folder).mkdir(mode=0o700)
        draft = private / "codekb/drafts" / ("b" * 32 + ".json")
        draft.write_bytes(codekb_draft._json({"id": "b" * 32}))
        approval = private / "codekb/approvals" / ("c" * 64 + ".json")
        approval.write_bytes(b"{}")
        draft.chmod(0o600)
        approval.chmod(0o600)
        self.write(OLD_GRAPH, "one\n", root)
        self.write(".dark-factory/codekb/architecture.md", "document\n", root)
        self.git("add", ".dark-factory", cwd=root)
        self.git("commit", "-qm", "old artifacts", cwd=root)
        self.write(OLD_GRAPH, "two\n", root)
        self.git("add", ".dark-factory", cwd=root)  # staged, not committed
        receipts = self.root / ".git/dark-factory-publications"
        receipts.mkdir(mode=0o700)
        blob = hashlib.sha256(b"two\n").hexdigest()
        (receipts / hashlib.sha256(OLD_GRAPH.encode()).hexdigest()).write_text(blob)
        return run_id, blob

    def check(self, run_id, blob):
        repo = Repository(self.root)
        self.assertEqual(Store(repo.state_dir).load(run_id)["run_id"], run_id)
        self.assertEqual(repo.state_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(codekb_draft._read_draft(repo, "b" * 32), {"id": "b" * 32})
        self.assertIsNotNone(codekb_draft._read_record(repo, "approvals", "c" * 64))
        self.assertFalse((self.root / ".git/dark-factory").exists())
        self.assertFalse((self.root / ".dark-factory").exists())
        self.assertEqual((self.root / GRAPH).read_text(), "two\n")
        self.assertEqual(self.git("show", f":{GRAPH}"), "two\n")
        self.assertEqual(self.git("ls-files", ".dark-factory"), "")
        self.assertEqual(self.git("diff", "--name-only"), "")
        receipt = self.root / ".git/dark-factory-publications" / hashlib.sha256(GRAPH.encode()).hexdigest()
        self.assertEqual(receipt.read_text(), blob)

    def test_commands_stop_until_the_migration_and_records_are_kept(self):
        run_id, blob = self.old_layout()
        head = self.git("rev-parse", "HEAD")
        code, output = self.cli("status", "--repo", str(self.root), "--run", run_id)
        self.assertEqual((code, output["error"]), (1, "storage_migration_required"))
        self.assertIn("storage migrate", output["next_action"])
        code, output = self.cli("codekb", "status", "--repo", str(self.root))
        self.assertEqual(output["error"], "storage_migration_required")
        self.assertFalse((self.root / "codekb").exists())
        code, output = self.cli("storage", "migrate", "--repo", str(self.root))
        self.assertEqual((code, output["status"], output["drafts"]), (0, "migrated", 1))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)  # staged only
        self.check(run_id, blob)
        code, output = self.cli("storage", "migrate", "--repo", str(self.root))
        self.assertEqual(output["status"], "nothing_to_migrate")

    def test_a_rerun_completes_an_interrupted_migration(self):
        run_id, blob = self.old_layout()
        real = storage._move
        interrupted = 0
        for stop_after in range(8):  # one more move succeeds on each run
            calls = []

            def move(source, target):
                if len(calls) == stop_after:
                    raise KeyboardInterrupt
                calls.append(source)
                real(source, target)

            try:
                with patch.object(storage, "_move", move):
                    storage.migrate(Repository(self.root))
                break
            except KeyboardInterrupt:
                interrupted += 1
                self.refused("storage_migration_required", storage.require_current, Repository(self.root))
        self.assertGreater(interrupted, 1)
        storage.migrate(Repository(self.root))
        self.check(run_id, blob)

    def test_across_file_systems_files_are_copied_and_verified(self):
        run_id, blob = self.old_layout()
        rename = os.rename

        def crossing(source, target):
            if ".git/dark-factory" in str(source):
                raise AssertionError("must not rename")
            rename(source, target)

        real = storage._move

        def copy(source, target):
            if source.is_dir():
                target.mkdir(mode=0o700, exist_ok=True)
                for child in sorted(source.iterdir()):
                    copy(child, target / child.name)
                source.rmdir()
            else:
                storage._copy_file(source, target)

        with patch.object(storage, "_move", lambda s, t: copy(s, t) if not os.path.lexists(t) else real(s, t)), \
                patch.object(storage.os, "rename", crossing):
            storage.migrate(Repository(self.root))
        self.check(run_id, blob)

    def test_different_content_at_the_new_place_is_not_overwritten(self):
        run_id, _ = self.old_layout()
        self.write(GRAPH, "mine\n")
        with self.assertRaises(storage.StorageError) as caught:
            storage.migrate(Repository(self.root))
        self.assertEqual(caught.exception.reason_code, "storage_migration_conflict")
        for path in (self.root / OLD_GRAPH, self.root / GRAPH):
            self.assertIn(str(path), str(caught.exception))
        self.assertEqual((self.root / GRAPH).read_text(), "mine\n")
        self.assertTrue((self.root / ".git/dark-factory/runs" / run_id).is_dir())
        self.assertTrue((self.root / OLD_GRAPH).is_file())

    def test_a_running_stage_stops_the_migration(self):
        run_id, _ = self.old_layout()
        with Store(self.root / ".git/dark-factory").hold_stage_admission(run_id):
            self.refused("storage_migration_busy", storage.migrate, Repository(self.root))
        self.assertTrue((self.root / ".git/dark-factory").is_dir())

    def test_a_linked_worktree_moves_its_artifacts_and_the_shared_records(self):
        linked = self.base / "linked"
        self.git("worktree", "add", "-q", str(linked), "-b", "linked")
        private = self.root / ".git/dark-factory"
        run_id = Store(private).create(Repository(self.root).revision)
        self.write(OLD_GRAPH, "one\n", linked)
        self.git("add", ".dark-factory", cwd=linked)
        self.assertEqual(storage.migrate(Repository(linked))["moved"], [GRAPH])
        self.assertEqual((linked / GRAPH).read_text(), "one\n")
        self.assertEqual(Store(Repository(self.root).state_dir).load(run_id)["run_id"], run_id)


if __name__ == "__main__":
    unittest.main()
