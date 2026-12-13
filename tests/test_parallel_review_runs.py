import concurrent.futures
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from factory.branch import create_review_branch
from factory.sources import Repository
from factory.state import StateError, Store


class ParallelReviewRunsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "parallel@example.invalid")
        self.git("config", "user.name", "Parallel Run Tests")
        self.write("README.md", "baseline\n")
        self.git("add", "README.md")
        self.git("commit", "-m", "baseline")
        self.repo = Repository(self.root)
        self.store = Store(self.repo.state_dir)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "replace").strip()

    def write(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        return destination

    @staticmethod
    def review_for(session):
        return {
            "verdict": "PASS",
            "session_id": session,
            "evidence": ["fixture review evidence"],
            "checks": [],
            "request_settings": {"model": "fixture-model", "effort": "standard"},
        }

    def test_same_base_runs_keep_state_artifacts_and_review_refs_independent(self):
        base = self.repo.revision
        run_a = self.store.create(base)
        run_b = self.store.create(base)
        self.assertNotEqual(run_a, run_b)
        db_a = self.store.run_dir(run_a) / "state.sqlite3"
        db_b = self.store.run_dir(run_b) / "state.sqlite3"
        self.assertNotEqual(db_a, db_b)

        original_head = self.git("rev-parse", "HEAD")
        original_index = self.git("write-tree")
        original_status = subprocess.run(
            ["git", "-C", str(self.root), "status", "--porcelain=v1", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
        entered = threading.Event()
        release = threading.Event()

        def produce_a(_state):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("synthetic gate did not release")
            return {"stage": "analyze", "private_marker": "ONLY_RUN_A"}

        def fail_b(_state):
            if not entered.wait(5):
                raise RuntimeError("run A did not enter its callback")
            raise RuntimeError("synthetic run B failure")

        def review_a(_artifact, _state):
            return self.review_for("reviewer-a")

        def review_b(_artifact, _state):
            return self.review_for("reviewer-b")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future_a = executor.submit(
                self.store.run_stage,
                run_a,
                "analyze",
                produce_a,
                review_a,
            )
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(StateError, "Stage analyze failed"):
                    self.store.run_stage(run_b, "analyze", fail_b, review_b)
            finally:
                release.set()
            artifact_a = future_a.result(timeout=5)

        self.assertEqual(artifact_a["private_marker"], "ONLY_RUN_A")
        self.assertEqual(self.store.get_artifact(run_a, "analyze"), artifact_a)
        with self.assertRaisesRegex(StateError, "has not passed review"):
            self.store.get_artifact(run_b, "analyze")
        state_a = self.store.load(run_a)
        state_b = self.store.load(run_b)
        self.assertEqual(state_a["stages"]["analyze"]["status"], "passed")
        self.assertEqual(state_b["stages"]["analyze"]["status"], "failed")
        self.assertEqual(state_a["revision"], base)
        self.assertEqual(state_b["revision"], base)

        branch_a = create_review_branch(
            self.repo,
            base,
            run_a,
            [{"path": "README.md", "content": "candidate for A\n"}],
        )
        branch_b = create_review_branch(
            self.repo,
            base,
            run_b,
            [{"path": "README.md", "content": "candidate for B\n"}],
        )
        self.assertEqual(branch_a["branch"], f"factory/{run_a}")
        self.assertEqual(branch_b["branch"], f"factory/{run_b}")
        self.assertNotEqual(branch_a["commit"], branch_b["commit"])
        for result in (branch_a, branch_b):
            self.assertEqual(
                self.git("rev-parse", f"refs/heads/{result['branch']}^"), base
            )
        self.assertEqual(
            self.git("show", f"{branch_a['branch']}:README.md"), "candidate for A"
        )
        self.assertEqual(
            self.git("show", f"{branch_b['branch']}:README.md"), "candidate for B"
        )

        self.assertEqual(self.git("rev-parse", "HEAD"), original_head)
        self.assertEqual(self.git("write-tree"), original_index)
        final_status = subprocess.run(
            ["git", "-C", str(self.root), "status", "--porcelain=v1", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
        self.assertEqual(final_status, original_status)


if __name__ == "__main__":
    unittest.main()
