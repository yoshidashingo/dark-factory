import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory import branch, self_host, workflow
from factory.sources import Repository
from factory.workflow import Factory


_IMAGE_ID = "sha256:" + "a" * 64


class CaptureAgent:
    def __init__(self):
        self.calls = []
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        self.sequence += 1
        self.calls.append(
            {
                "stage": stage,
                "role": role,
                "instructions": instructions,
                "data": data,
                "schema": schema,
            }
        )
        if role != "reviewer":
            raise AssertionError(f"Unexpected {role} call for {stage}")
        return (
            {
                "verdict": "PASS",
                "evidence": ["The pinned analysis evidence was reviewed."],
                "reason_code": "none",
                "feedback_ids": [],
            },
            {
                "session_id": f"analysis-review-{self.sequence}",
                "requested_model": "gpt-6.3-astra",
                "requested_effort": "max",
            },
        )


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return result.stdout.decode("utf-8", "strict").strip()


def _make_repo(root: Path, files: dict[str, str | bytes]) -> Repository:
    root.mkdir(parents=True)
    _git(root, "init", "--initial-branch=main")
    _git(root, "config", "user.email", "factory-tests@example.invalid")
    _git(root, "config", "user.name", "Factory Tests")
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    _git(root, "add", "--", *files)
    _git(root, "commit", "-m", "add analysis fixture")
    return Repository(root)


def _scoped_factory(root: Path, repo: Repository, paths: tuple[str, ...]):
    root.mkdir(parents=True, exist_ok=True)
    recipe = {
        "version": 1,
        "image": _IMAGE_ID,
        "argv": [
            "python3",
            "-I",
            "-m",
            "http.server",
            "8765",
            "--bind",
            "127.0.0.1",
            "--directory",
            "/workspace",
        ],
        "port": 8765,
        "health_path": "/",
        "checks": [
            {
                "id": "static-check",
                "category": "static",
                "description": "Check the local fixture.",
                "argv": ["python3", "-I", "-c", "pass"],
            }
        ],
    }
    fixture = root / "issue.json"
    fixture.write_text(
        json.dumps(
            {
                "number": 7,
                "title": "Review the checkout page",
                "body": "Check the approved paths.",
                "state": "OPEN",
                "url": "https://github.com/example/project/issues/7",
                "repository": "example/project",
            }
        ),
        encoding="utf-8",
    )
    issue = workflow.sources.read_issue(repo, "example/project#7", fixture)
    grant_payload = {
        "schema_version": 1,
        "repo_root": str(repo.root),
        "git_common_dir": str(repo.state_dir.parent),
        "base_revision": repo.revision,
        "issue": "example/project#7",
        "issue_sha256": self_host.issue_digest(issue, repo.revision),
        "paths": list(paths),
        "runner_sha256": self_host.runner_sha256(),
        "recipe_sha256": self_host.recipe_digest(recipe),
        "image_id": _IMAGE_ID,
    }
    grant_path = root.resolve() / "operator-grant.json"
    grant_path.write_text(json.dumps(grant_payload), encoding="utf-8")
    grant_path.chmod(0o600)
    grant = self_host.load_grant(grant_path, repo)
    return Factory(repo, CaptureAgent(), recipe, self_host=grant), grant


class AnalysisFullSourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def _run_analyze(self, factory: Factory):
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        call = next(
            item
            for item in factory.agents.calls
            if item["stage"] == "analyze" and item["role"] == "reviewer"
        )
        return run_id, call

    def test_live_review_receives_complete_pinned_file_tail_and_not_worktree(self):
        pinned = "A" * 2_000 + "PINNED_TAIL_AFTER_1000_SENTINEL\n"
        repo = _make_repo(
            self.root / "repo",
            {"README.md": pinned, "index.html": "<h1>Checkout</h1>\n"},
        )
        pinned_blob = _git(repo.root, "rev-parse", f"{repo.revision}:README.md")
        (repo.root / "README.md").write_text(
            "WORKTREE_ONLY_SENTINEL\n", encoding="utf-8"
        )
        factory = Factory(repo, CaptureAgent())

        run_id, call = self._run_analyze(factory)
        data = call["data"]
        source = next(
            item
            for item in data["prerequisites"]["pinned_source_files"]
            if item["path"] == "README.md"
        )
        self.assertEqual(source["blob"], pinned_blob)
        self.assertEqual(source["content"], pinned)
        self.assertIn("PINNED_TAIL_AFTER_1000_SENTINEL", source["content"])
        self.assertNotIn("WORKTREE_ONLY_SENTINEL", json.dumps(data))
        detail = next(
            item
            for item in data["artifact"]["file_details"]["items"]
            if item["path"] == "README.md"
        )
        self.assertEqual(detail["excerpt"], "")
        persisted = factory.store.load(run_id)["stages"]["analyze"]["artifact"]
        self.assertNotIn("pinned_source_files", persisted)

    def test_live_context_respects_file_count_and_serialized_byte_budget(self):
        files = {
            f"src/file_{index:02}.txt": f"FILE_{index:02}_START\n" + "界" * 15_000
            for index in range(8)
        }
        repo = _make_repo(self.root / "budget-repo", files)
        factory = Factory(repo, CaptureAgent())

        _run_id, call = self._run_analyze(factory)
        context = call["data"]["prerequisites"]["pinned_source_files"]
        self.assertLessEqual(len(context), workflow.MAX_CONTEXT_FILES)
        self.assertEqual([item["path"] for item in context], sorted(files))
        self.assertLessEqual(
            len(workflow._json_text(context).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        omitted = [item for item in context if item["content"] is None]
        self.assertTrue(omitted)
        for item in omitted:
            self.assertEqual(
                item["omission_reason"], "serialized_source_context_byte_limit"
            )
            self.assertNotIn("excerpt", item)
            self.assertNotIn("界", json.dumps(item, ensure_ascii=False))
        full_paths = {item["path"] for item in context if isinstance(item["content"], str)}
        for item in call["data"]["artifact"]["file_details"]["items"]:
            if item["path"] not in full_paths:
                self.assertEqual(item["excerpt"], "")

    def test_scoped_live_review_includes_only_exact_paths_and_approved_new_path(self):
        repo = _make_repo(
            self.root / "scoped-repo",
            {
                "docs/self-host-migration.md": "<h1>PINNED_ALLOWED_CONTENT</h1>\n",
                "README.md": "OUT_OF_SCOPE_CONTENT_SENTINEL\n",
            },
        )
        (repo.root / "docs/self-host-migration.md").write_text(
            "WORKTREE_CHANGED_CONTENT_SENTINEL\n", encoding="utf-8"
        )
        (repo.root / "local-only.txt").write_text(
            "UNTRACKED_LOCAL_CONTENT_SENTINEL\n", encoding="utf-8"
        )
        factory, _grant = _scoped_factory(
            self.root / "scoped-meta",
            repo,
            ("docs/self-host-migration.md", "docs/self-hosting.md"),
        )

        _run_id, call = self._run_analyze(factory)
        context = call["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(
            [item["path"] for item in context],
            ["docs/self-host-migration.md", "docs/self-hosting.md"],
        )
        self.assertEqual(context[0]["content"], "<h1>PINNED_ALLOWED_CONTENT</h1>\n")
        self.assertEqual(
            context[1],
            {"path": "docs/self-hosting.md", "blob": None, "content": None},
        )
        serialized = json.dumps(call["data"], ensure_ascii=False)
        self.assertNotIn("OUT_OF_SCOPE_CONTENT_SENTINEL", serialized)
        self.assertNotIn("WORKTREE_CHANGED_CONTENT_SENTINEL", serialized)
        self.assertNotIn("UNTRACKED_LOCAL_CONTENT_SENTINEL", serialized)
        details = call["data"]["artifact"]["file_details"]["items"]
        self.assertEqual([item["path"] for item in details], ["docs/self-host-migration.md"])
        self.assertEqual(details[0]["excerpt"], "")

    def test_scoped_metadata_is_reserved_before_near_budget_blobs(self):
        first_blob = "A" * (workflow.MAX_SOURCE_CONTEXT_JSON_BYTES - 150)
        context = [
            {"path": "00-large.txt", "blob": "a" * 40, "content": first_blob},
            {"path": "01-later.txt", "blob": "b" * 40, "content": "LATER_FULL_CONTENT"},
        ]

        result = workflow._bounded_scoped_review_context(context)

        self.assertIsNone(result[0]["content"])
        self.assertEqual(
            result[0]["omission_reason"], "serialized_source_context_byte_limit"
        )
        self.assertEqual(result[1]["content"], "LATER_FULL_CONTENT")
        self.assertLessEqual(
            len(workflow._json_text(result).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )

    def test_scoped_live_packer_keeps_later_file_after_escaped_blob_omission(self):
        escaped_first = "A\n" * 127_900
        later = "LATER_SMALL_APPROVED_FILE_" + "L" * 300
        self.assertLess(
            len(escaped_first.encode("utf-8")), workflow.MAX_SOURCE_CONTEXT_JSON_BYTES
        )
        self.assertGreater(
            len((escaped_first + later).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        repo = _make_repo(
            self.root / "escaped-scoped-repo",
            {
                "docs/self-host-migration.md": escaped_first,
                "docs/self-hosting.md": later,
            },
        )
        factory, _grant = _scoped_factory(
            self.root / "escaped-scoped-meta",
            repo,
            ("docs/self-host-migration.md", "docs/self-hosting.md"),
        )

        _run_id, call = self._run_analyze(factory)
        context = call["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(
            [item["path"] for item in context],
            ["docs/self-host-migration.md", "docs/self-hosting.md"],
        )
        self.assertIsNone(context[0]["content"])
        self.assertEqual(
            context[0]["omission_reason"], "serialized_source_context_byte_limit"
        )
        self.assertEqual(context[1]["content"], later)
        self.assertLessEqual(
            len(workflow._json_text(context).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        self.assertEqual(len(factory.agents.calls), 1)

    def test_scoped_context_omissions_keep_default_failures_and_reject_secret_or_binary(self):
        large_repo = _make_repo(
            self.root / "large-repo",
            {
                "docs/self-hosting.md": "L" * (workflow.MAX_SOURCE_CONTEXT_JSON_BYTES + 100)
            },
        )
        _large_factory, large_grant = _scoped_factory(
            self.root / "large-meta", large_repo, ("docs/self-hosting.md",)
        )
        with self.assertRaisesRegex(branch.BranchError, "exceeds max_bytes"):
            branch.scoped_source_context(
                large_repo,
                large_repo.revision,
                large_grant,
                max_bytes=workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
            )
        omitted = branch.scoped_source_context(
            large_repo,
            large_repo.revision,
            large_grant,
            max_bytes=workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
            allow_omissions=True,
        )
        self.assertEqual(
            omitted,
            [
                {
                    "path": "docs/self-hosting.md",
                    "blob": _git(
                        large_repo.root,
                        "rev-parse",
                        f"{large_repo.revision}:docs/self-hosting.md",
                    ),
                    "content": None,
                    "omission_reason": "serialized_source_context_byte_limit",
                }
            ],
        )

        secret_content = "pass" + "word = " + '"do-not-send"\n'
        for label, content, expected in (
            ("binary", b"plain\x00utf8", "binary NUL"),
            ("secret", secret_content, "secret pattern"),
        ):
            with self.subTest(kind=label):
                path = "docs/self-hosting.md"
                repo = _make_repo(self.root / f"{label}-repo", {path: content})
                _factory, grant = _scoped_factory(
                    self.root / f"{label}-meta", repo, (path,)
                )
                with self.assertRaisesRegex(branch.BranchError, expected):
                    branch.scoped_source_context(
                        repo,
                        repo.revision,
                        grant,
                        max_bytes=workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
                        allow_omissions=True,
                    )


if __name__ == "__main__":
    unittest.main()
