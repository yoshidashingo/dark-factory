import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.sources import (
    CorruptGitHead,
    GRAPH_SCHEMA_VERSION,
    InitialCommitRequired,
    NotGitRepository,
    Repository,
    SourceError,
    UnbornBranchNeedsReview,
    analyze,
    build_graph,
    graph_provenance,
    query_graph,
    read_issue,
    validate_committed_paths,
)


class SourcesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "codex-tests@example.invalid")
        self.git("config", "user.name", "Codex Tests")
        self.write("README.md", "# fixture\n")
        self.git("add", "README.md")
        self.git("commit", "-m", "initial")
        self.repo = Repository(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, *args, input_bytes=None):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "replace").strip()

    def write(self, relative_path, content):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def commit_all(self, message="fixture update"):
        self.git("add", "--", ".")
        self.git("commit", "-m", message)

    def write_issue_fixture(self, payload):
        path = Path(self.temporary.name) / "issue.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_repository_distinguishes_empty_init_corrupt_git_and_non_git(self):
        empty = Path(self.temporary.name) / "empty-init"
        empty.mkdir()
        subprocess.run(
            ["git", "init", "--initial-branch=topic/開始", str(empty)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        with self.assertRaises(InitialCommitRequired) as initial:
            Repository(empty)
        self.assertEqual(initial.exception.factory_failure_class, "initial_commit_required")

        corrupt_head = Path(self.temporary.name) / "corrupt-head"
        corrupt_head.mkdir()
        subprocess.run(
            ["git", "init", "--initial-branch=main", str(corrupt_head)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        (corrupt_head / ".git" / "HEAD").write_text("not-a-valid-head\n", encoding="utf-8")
        with self.assertRaises(CorruptGitHead) as head_error:
            Repository(corrupt_head)
        self.assertEqual(head_error.exception.factory_failure_class, "corrupt_git_head")

        broken_ref = Path(self.temporary.name) / "broken-ref"
        broken_ref.mkdir()
        subprocess.run(
            ["git", "init", "--initial-branch=main", str(broken_ref)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        (broken_ref / ".git" / "refs" / "heads" / "main").write_text(
            "0" * 40 + "\n", encoding="ascii"
        )
        with self.assertRaises(CorruptGitHead):
            Repository(broken_ref)

        non_git = Path(self.temporary.name) / "not-a-repository"
        non_git.mkdir()
        with self.assertRaises(NotGitRepository) as non_git_error:
            Repository(non_git)
        self.assertEqual(non_git_error.exception.factory_failure_class, "not_a_git_repository")

        other_ref = Path(self.temporary.name) / "other-ref"
        other_ref.mkdir()
        subprocess.run(
            ["git", "init", "--initial-branch=main", str(other_ref)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        (other_ref / "README.md").write_text("synthetic commit\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(other_ref), "add", "README.md"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(other_ref), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        (other_ref / ".git" / "HEAD").write_text("ref: refs/heads/unborn\n", encoding="ascii")
        with self.assertRaises(UnbornBranchNeedsReview) as branch_error:
            Repository(other_ref)
        self.assertEqual(branch_error.exception.factory_failure_class, "unborn_branch")

        nested = corrupt_head / "src" / "deep"
        nested.mkdir(parents=True)
        with self.assertRaises(CorruptGitHead):
            Repository(nested)

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            unreadable = Path(self.temporary.name) / "unreadable"
            (unreadable / "src").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(unreadable)], check=True)
            (unreadable / ".git").chmod(0)
            try:
                with self.assertRaises(CorruptGitHead):
                    Repository(unreadable / "src")
            finally:
                (unreadable / ".git").chmod(0o700)

        # Places without a worktree of their own beside or inside a healthy repository.
        bare = self.root / "nested.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        empty_metadata = Path(self.temporary.name) / "empty-metadata"
        (empty_metadata / ".git").mkdir(parents=True)
        (empty_metadata / "below").mkdir()
        for place in (self.root / ".git", self.root / ".git" / "refs", bare, empty_metadata / "below"):
            with self.subTest(place.name), self.assertRaises(NotGitRepository):
                Repository(place)
        shutil.rmtree(bare)

        lost_ref = Path(self.temporary.name) / "lost-ref"
        subprocess.run(["git", "-c", "core.logAllRefUpdates=true", "clone", "-q", str(self.root), str(lost_ref)], check=True, capture_output=True)
        git = lost_ref / ".git"
        self.assertTrue((git / "logs" / "HEAD").stat().st_size)
        shutil.rmtree(git / "refs")
        (git / "refs" / "heads").mkdir(parents=True)
        (git / "packed-refs").unlink(missing_ok=True)
        with self.assertRaises(UnbornBranchNeedsReview):
            Repository(lost_ref)
        # Without a usable log, the commit objects still show that there was a history.
        (git / "logs" / "HEAD").write_bytes(b"")
        with self.assertRaises(UnbornBranchNeedsReview):
            Repository(lost_ref)
        shutil.rmtree(git / "logs")
        with self.assertRaises(UnbornBranchNeedsReview):
            Repository(lost_ref)
        # Staged files alone are not a history.
        (empty / "draft.txt").write_text("draft", encoding="utf-8")
        subprocess.run(["git", "-C", str(empty), "add", "draft.txt"], check=True)
        with self.assertRaises(InitialCommitRequired):
            Repository(empty)

        committed = Repository(self.root)
        self.assertEqual(committed.revision, self.repo.revision)

    def add_raw_tree(self, entries):
        """Install an arbitrary tree so case-colliding names work on any FS."""
        records = []
        for path, content in entries:
            blob_id = self.git("hash-object", "-w", "--stdin", input_bytes=content.encode("utf-8"))
            records.append(f"100644 blob {blob_id}\t".encode("ascii") + path.encode("utf-8") + b"\0")
        tree_id = self.git("mktree", "-z", input_bytes=b"".join(records))
        commit_id = self.git("commit-tree", tree_id, "-m", "raw path fixture")
        self.git("update-ref", "refs/heads/main", commit_id)

    def test_analyze_reads_committed_blobs_and_reports_omissions_without_contents(self):
        self.write("README.md", "# Project\n\n[guide](docs/guide.md)\n")
        self.write("docs/guide.md", "See [app](../src/pkg/app.py).\n")
        self.write("src/pkg/app.py", "from .helper import run\n\ndef app():\n    return run()\n")
        self.write("src/pkg/helper.py", "def run():\n    return 'committed'\n")
        self.write("tests/test_app.py", "from pkg.app import app\n")
        self.write(".env", "PASSWORD=do-not-include-this\n")
        self.write("credentials.json", '{"token"' ':"do-not-include-this"}\n')
        self.write("private-config.py", "pass" "word = " '"synthetic-secret-value"\n')
        self.write("docs/key-example.md", "-----BEGIN " "PRIVATE KEY-----\n")
        self.write("docs/config-example.md", "pass" "word = " '"synthetic-secret-value"\n')
        self.write("binary.dat", b"\x00\x01\x02")
        self.write("linked.txt", "target\n")
        (self.root / "symlink.txt").symlink_to("linked.txt")
        self.commit_all()

        repo = Repository(self.root)
        captured = repo.revision
        self.write("src/pkg/app.py", "from .helper import changed\n")
        self.write("untracked.py", "raise RuntimeError('must not read')\n")
        result = analyze(repo, captured)
        by_path = {entry["path"]: entry for entry in result["files"]}

        self.assertEqual(result["revision"], captured)
        self.assertIn("return 'committed'", by_path["src/pkg/helper.py"]["excerpt"])
        self.assertIn("return run()", by_path["src/pkg/app.py"]["excerpt"])
        for excluded in (
            ".env",
            "credentials.json",
            "private-config.py",
            "docs/key-example.md",
            "docs/config-example.md",
            "binary.dat",
            "symlink.txt",
            "untracked.py",
        ):
            self.assertNotIn(excluded, by_path)
        details = result["summary"]["omission_details"]
        by_omitted_path = {detail.get("path"): detail for detail in details if "path" in detail}
        self.assertEqual(by_omitted_path[".env"]["reason"], "sensitive_name")
        self.assertEqual(by_omitted_path["private-config.py"]["reason"], "obvious_secret_content")
        self.assertEqual(by_omitted_path["docs/key-example.md"]["reason"], "obvious_secret_content")
        self.assertEqual(by_omitted_path["docs/config-example.md"]["reason"], "obvious_secret_content")
        self.assertNotIn("excerpt", by_omitted_path["private-config.py"])
        self.assertGreaterEqual(result["summary"]["omitted_files"], 4)

    def test_graph_has_resolvable_import_documentation_and_test_edges(self):
        self.write("README.md", "# Project\n\n[guide](docs/guide.md)\n")
        self.write("docs/guide.md", "See [app](../src/pkg/app.py).\n")
        self.write("src/pkg/app.py", "from .helper import run\n")
        self.write("src/pkg/helper.py", "def run():\n    return 1\n")
        self.write("tests/test_app.py", "from pkg.app import run\n")
        self.commit_all()

        analysis = analyze(self.repo, "HEAD")
        graph = build_graph(analysis)
        self.assertEqual(graph["schema_version"], GRAPH_SCHEMA_VERSION)
        node_ids = {node["id"] for node in graph["nodes"]}
        self.assertTrue(graph["edges"])
        for edge in graph["edges"]:
            self.assertIn(edge["source"], node_ids)
            self.assertIn(edge["target"], node_ids)
            self.assertEqual(edge["revision"], graph["revision"])
            self.assertEqual(edge["evidence"]["revision"], graph["revision"])
            self.assertGreaterEqual(edge["evidence"]["line"], 1)

        kinds = {(edge["kind"], edge["evidence"]["path"]) for edge in graph["edges"]}
        self.assertIn(("imports", "src/pkg/app.py"), kinds)
        self.assertIn(("tests", "tests/test_app.py"), kinds)
        self.assertIn(("documents", "README.md"), kinds)
        self.assertIn(("documents", "docs/guide.md"), kinds)
        provenance = {
            (edge["kind"], edge["evidence"]["path"]): edge["evidence"]["provenance"]
            for edge in graph["edges"]
        }
        self.assertEqual(
            provenance[("imports", "src/pkg/app.py")],
            {"classification": "INFERRED", "method": "python-import"},
        )
        self.assertEqual(
            provenance[("documents", "README.md")],
            {"classification": "EXTRACTED", "method": "markdown-link"},
        )
        hit = query_graph(graph, "helper")
        self.assertEqual(hit["graph_schema_version"], GRAPH_SCHEMA_VERSION)
        self.assertTrue(any(item["node"]["path"] == "src/pkg/helper.py" for item in hit["hits"]))

    def test_graph_provenance_is_allowlisted_fresh_and_method_consistent(self):
        original = {"classification": "EXTRACTED", "method": "markdown-link", "extra": "discard"}
        cleaned = graph_provenance(original)
        self.assertEqual(cleaned, {"classification": "EXTRACTED", "method": "markdown-link"})
        self.assertIsNot(cleaned, original)
        cleaned["method"] = "changed"
        self.assertEqual(original["method"], "markdown-link")
        for invalid in (
            None,
            "markdown-link",
            {},
            {"method": "unknown", "classification": "EXTRACTED"},
            {"method": "markdown-link", "classification": "INFERRED"},
            {"method": "python-import", "classification": "EXTRACTED"},
            {"method": "markdown-wiki-path", "classification": "INFERRED"},
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(graph_provenance(invalid))

    def test_query_graph_leaves_legacy_schema_and_missing_provenance_uninvented(self):
        legacy = {
            "revision": self.repo.revision,
            "nodes": [
                {"id": "file:README.md", "kind": "file", "path": "README.md", "excerpt": "legacy"},
                {"id": "file:docs.md", "kind": "file", "path": "docs.md", "excerpt": "legacy"},
            ],
            "edges": [
                {
                    "source": "file:README.md",
                    "target": "file:docs.md",
                    "evidence": {"revision": self.repo.revision, "path": "README.md", "line": 1},
                }
            ],
        }
        result = query_graph(legacy, "README")
        self.assertNotIn("graph_schema_version", result)
        self.assertNotIn("provenance", result["hits"][0]["edges"][0]["evidence"])

    def test_wiki_links_resolve_only_safe_unique_markdown_targets(self):
        self.write(
            "README.md",
            r"""# Wiki fixture

Bare ambiguous: [[Page]]
Bare unique: [[Only]]
Explicit source relative: [[Page.md#intro|alias]]
Relative extensionless: [[docs/Relative]]
Explicit relative extensionless: [[docs/Relative.md]]
Directory index: [manual](manual/)
Multiline Markdown: [a label
continued](docs/Relative.md)

Inline `[[Only]]` and `` `[[Only]]` `` remain code.

```markdown
[[Only]]
```

~~~
[[Only]]
~~~

> ```markdown
> [[Only]]
> ```

    [[Only]]

<!-- [[Only]] -->
Escaped: \[[Only]]
Image: ![[Only]]
[ref]: [[Only]]
Nested: [[Outer [[Only]]]]
Nested Markdown: [outer [[Only]]](docs/Relative.md)
External: [[https://example.invalid/Only.md]]
Escape path: [[../../Only.md]]
Untracked: [[Untracked.md]]
Excluded: [[secrets/Hidden.md]]
Self: [[README.md]]
""",
        )
        self.write("Page.md", "# Root page\n")
        self.write("docs/Page.md", "# Ambiguous page A\n")
        self.write("reference/Page.markdown", "# Ambiguous page B\n")
        self.write("docs/Only.markdown", "# Unique page\n")
        self.write("docs/Relative.md", "# Relative page\n")
        self.write("manual/index.md", "# Manual\n")
        self.write("secrets/Hidden.md", "# hidden\n")
        self.write("Untracked.md", "# untracked\n")
        self.git("add", "README.md", "Page.md", "docs", "reference", "manual", "secrets")
        self.git("commit", "-m", "wiki fixture")

        analysis = analyze(self.repo, "HEAD")
        graph = build_graph(analysis)
        paths = {file["path"] for file in analysis["files"]}
        self.assertNotIn("secrets/Hidden.md", paths)
        self.assertNotIn("Untracked.md", paths)
        edges = [edge for edge in graph["edges"] if edge["evidence"]["path"] == "README.md"]
        targets = {}
        for edge in edges:
            provenance = edge["evidence"]["provenance"]
            targets.setdefault(edge["target"], set()).add(
                (provenance["classification"], provenance["method"])
            )
        self.assertEqual(
            targets,
            {
                "file:Page.md": {("EXTRACTED", "markdown-wiki-path")},
                "file:docs/Only.markdown": {("INFERRED", "markdown-wiki-resolution")},
                "file:docs/Relative.md": {
                    ("INFERRED", "markdown-wiki-resolution"),
                    ("EXTRACTED", "markdown-wiki-path"),
                    ("EXTRACTED", "markdown-link"),
                },
                "file:manual/index.md": {("INFERRED", "markdown-directory-index")},
            },
        )
        self.assertEqual(
            sum(1 for edge in edges if edge["target"] == "file:docs/Relative.md"),
            3,
            "wiki paths and explicit Markdown links on multiline labels should be retained",
        )
        self.assertEqual(
            sorted((edge["target"], edge["evidence"]["line"]) for edge in edges),
            sorted(
                [
                    ("file:docs/Only.markdown", 4),
                    ("file:Page.md", 5),
                    ("file:docs/Relative.md", 6),
                    ("file:docs/Relative.md", 7),
                    ("file:manual/index.md", 8),
                    ("file:docs/Relative.md", 9),
                ]
            ),
        )

    def test_markdown_comments_and_fences_do_not_hide_later_links(self):
        self.write(
            "README.md",
            """```markdown
<!-- unclosed comment in fenced code
[[Target]]
```
After fence: [[Target]]
<!--
```markdown
[[Target]]
-->
After comment: [[Target]]
""",
        )
        self.write("Target.md", "# target\n")
        self.commit_all()

        graph = build_graph(analyze(self.repo, "HEAD"))
        edges = [edge for edge in graph["edges"] if edge["evidence"]["path"] == "README.md"]
        self.assertEqual(
            [(edge["target"], edge["evidence"]["line"]) for edge in edges],
            [("file:Target.md", 5), ("file:Target.md", 10)],
        )

    def test_inline_code_and_unmatched_ticks_preserve_live_markdown_links(self):
        self.write(
            "README.md",
            r"""A literal `<!--` example. See [Page](Page.md) and [[Other]].
Inline example: `<!-- literal --> [[Page]]`. Actual: [[Other]].
Unmatched before blank: `

Wiki link after blank: [[Other]]

Another unmatched `

Markdown link after blank: [Page](Page.md)

Cross line code begins `with comment
<!-- literal --> [[Page]]
and closes` then [[Other]]
""",
        )
        self.write("Page.md", "# page\n")
        self.write("Other.md", "# other\n")
        self.commit_all()

        graph = build_graph(analyze(self.repo, "HEAD"))
        edges = [edge for edge in graph["edges"] if edge["evidence"]["path"] == "README.md"]
        self.assertEqual(
            sorted((edge["target"], edge["evidence"]["line"]) for edge in edges),
            sorted(
                [
                    ("file:Page.md", 1),
                    ("file:Other.md", 1),
                    ("file:Other.md", 2),
                    ("file:Other.md", 5),
                    ("file:Page.md", 9),
                    ("file:Other.md", 13),
                ]
            ),
        )

    def test_wiki_alias_without_anchor_resolves_to_the_file(self):
        self.write("README.md", "[[Page|alias]]\n")
        self.write("Page.md", "# page\n")
        self.commit_all()

        graph = build_graph(analyze(self.repo, "HEAD"))
        edges = [edge for edge in graph["edges"] if edge["evidence"]["path"] == "README.md"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["target"], "file:Page.md")
        self.assertEqual(edges[0]["evidence"]["line"], 1)
        self.assertEqual(
            edges[0]["evidence"]["provenance"],
            {"classification": "INFERRED", "method": "markdown-wiki-resolution"},
        )

    def test_markdown_block_starts_end_unmatched_inline_code_paragraphs(self):
        cases = [
            (
                "ATX heading",
                ("Start ` unmatched", "# Heading [Page](Page.md) `"),
                ((2, "markdown-link"),),
            ),
            (
                "list item",
                ("Start ` unmatched", "- [Page](Page.md) `"),
                ((2, "markdown-link"),),
            ),
            (
                "blockquote transition",
                ("Start ` unmatched", "> Wiki: [[Page]] `"),
                ((2, "markdown-wiki-resolution"),),
            ),
            (
                "thematic break",
                (
                    "Start ` unmatched",
                    "---",
                    "Markdown: [Page](Page.md)",
                    "Wiki: [[Page]]",
                ),
                ((3, "markdown-link"), (4, "markdown-wiki-resolution")),
            ),
        ]
        lines = []
        expected = []
        expected_by_case = []
        for name, block, links in cases:
            if lines:
                lines.append("")
            block_start = len(lines) + 1
            lines.extend(block)
            case_expected = [
                (block_start + line - 1, "file:Page.md", method)
                for line, method in links
            ]
            expected.extend(case_expected)
            expected_by_case.append((name, case_expected))
        self.write("README.md", "\n".join(lines) + "\n")
        self.write("Page.md", "# page\n")
        self.commit_all()

        graph = build_graph(analyze(self.repo, "HEAD"))
        edges = [edge for edge in graph["edges"] if edge["evidence"]["path"] == "README.md"]
        actual = sorted(
            (
                edge["evidence"]["line"],
                edge["target"],
                edge["evidence"]["provenance"]["method"],
            )
            for edge in edges
        )
        self.assertEqual(actual, sorted(expected))
        for name, case_expected in expected_by_case:
            with self.subTest(case=name):
                for edge in case_expected:
                    self.assertIn(edge, actual)

    def test_wiki_bare_explicit_filename_falls_back_only_when_globally_unique(self):
        self.write("README.md", "[[Page.md]]\n[[Shared.md]]\n")
        self.write("elsewhere/Page.md", "# unique filename\n")
        self.write("one/Shared.md", "# shared one\n")
        self.write("two/Shared.md", "# shared two\n")
        self.commit_all()

        graph = build_graph(analyze(self.repo, "HEAD"))
        targets = {
            edge["target"]: edge["evidence"]["provenance"]
            for edge in graph["edges"]
            if edge["evidence"]["path"] == "README.md"
        }
        self.assertEqual(
            targets,
            {
                "file:elsewhere/Page.md": {
                    "classification": "INFERRED",
                    "method": "markdown-wiki-resolution",
                }
            },
        )

    def test_truncated_markdown_excerpt_drops_its_incomplete_final_line(self):
        target_path = "Page.md"
        padding = "x" * (4000 - len("[[Page.md]]"))
        self.write("README.md", padding + "[[Page.md]] trailing source text")
        self.write(target_path, "# page\n")
        self.commit_all()

        analysis = analyze(self.repo, "HEAD")
        graph = build_graph(analysis)
        self.assertTrue(next(file for file in analysis["files"] if file["path"] == "README.md")["excerpt_truncated"])
        self.assertFalse(
            any(edge["evidence"]["path"] == "README.md" for edge in graph["edges"]),
            "a complete-looking token at the excerpt cutoff must not create evidence from a partial line",
        )

    def test_revision_is_captured_and_bad_revision_is_not_interpreted_by_shell(self):
        initial = self.repo.revision
        with self.assertRaises(AttributeError):
            self.repo._revision = "0" * 40
        self.write("later.txt", "later\n")
        self.commit_all()
        self.assertEqual(self.repo.revision, initial)
        self.assertNotIn("later.txt", {entry["path"] for entry in analyze(self.repo, initial)["files"]})
        with self.assertRaises(SourceError):
            analyze(self.repo, "HEAD; touch should-not-exist")
        self.assertFalse((self.root / "should-not-exist").exists())

    def test_replace_refs_cannot_substitute_committed_source_content(self):
        original = self.repo.revision
        self.write("README.md", "replacement content\n")
        self.commit_all("replacement commit")
        replacement = self.git("rev-parse", "HEAD")
        self.git("replace", original, replacement)

        result = analyze(self.repo, original)
        readme = next(entry for entry in result["files"] if entry["path"] == "README.md")
        self.assertEqual(result["revision"], original)
        self.assertIn("# fixture", readme["excerpt"])
        self.assertNotIn("replacement content", readme["excerpt"])

    def test_git_environment_cannot_redirect_repository_reads(self):
        bogus_git_dir = str(Path(self.temporary.name) / "other.git")
        with patch.dict(
            os.environ,
            {
                "GIT_DIR": bogus_git_dir,
                "GIT_WORK_TREE": self.temporary.name,
                "GIT_COMMON_DIR": bogus_git_dir,
                "GIT_OBJECT_DIRECTORY": bogus_git_dir,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": bogus_git_dir,
                "GIT_NAMESPACE": "foreign",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "remote.origin.url",
                "GIT_CONFIG_VALUE_0": "https://github.com/attacker/redirect.git",
            },
        ):
            repo = Repository(self.root)
            result = analyze(repo, repo.revision)
        self.assertEqual(repo.root, self.root.resolve())
        self.assertIn("README.md", {entry["path"] for entry in result["files"]})

    def test_graph_rejects_malformed_blob_and_excerpt_evidence(self):
        analysis = analyze(self.repo, self.repo.revision)
        bad_blob = dict(analysis)
        bad_blob["files"] = [dict(entry) for entry in analysis["files"]]
        bad_blob["files"][0]["blob"] = "not-a-blob"
        with self.assertRaises(SourceError):
            build_graph(bad_blob)

        bad_line = dict(analysis)
        bad_line["files"] = [dict(entry) for entry in analysis["files"]]
        bad_line["files"][0]["excerpt_lines"] += 1
        with self.assertRaises(SourceError):
            build_graph(bad_line)

    def test_state_dir_uses_common_git_metadata_and_path_validation_reports_names(self):
        self.assertEqual(self.repo.state_dir.name, "dark-factory")
        self.assertEqual(self.repo.state_dir.parent, (self.root / ".git").resolve())
        self.add_raw_tree(
            [
                ("Name.txt", "one"),
                ("name.TXT", "two"),
                ("café.txt", "three"),
                ("cafe\u0301.txt", "four"),
                ("CON.txt", "reserved"),
                ("bad?.txt", "invalid"),
                ("bad\\name.txt", "invalid"),
                ("trailing.", "invalid"),
            ]
        )
        report = validate_committed_paths(self.repo, "HEAD")
        self.assertFalse(report["valid"])
        reasons = {item["reason"] for item in report["violations"]}
        self.assertIn("windows_reserved_device_name", reasons)
        self.assertIn("windows_invalid_character", reasons)
        self.assertIn("windows_trailing_space_or_period", reasons)
        self.assertEqual(len(report["collisions"]), 2)

    def test_issue_fixtures_are_bound_to_the_repo_and_exact_reference(self):
        self.git("remote", "add", "origin", "https://github.com/acme/widget.git")
        fixture = self.write_issue_fixture(
            {
                "number": 12,
                "title": "Fixture issue",
                "body": "Offline only",
                "url": "https://github.com/acme/widget/issues/12",
                "state": "open",
                "repository": {"full_name": "acme/widget"},
            }
        )
        for reference in (
            "12",
            "#12",
            "acme/widget#12",
            "https://github.com/acme/widget/issues/12",
        ):
            issue = read_issue(self.repo, reference, fixture=fixture)
            self.assertEqual(issue["number"], 12)
            self.assertEqual(issue["repository"], "acme/widget")
            self.assertEqual(issue["state"], "OPEN")

        for reference in (
            "other/widget#12",
            "https://github.com/other/widget/issues/12",
            "https://github.com.evil/acme/widget/issues/12",
            "https://github.com/acme/widget/issues/12?redirect=1",
            "https://github.com:invalid/acme/widget/issues/12",
            "--help",
        ):
            with self.subTest(reference=reference), self.assertRaises(SourceError):
                read_issue(self.repo, reference, fixture=fixture)

        redirected = self.write_issue_fixture(
            {
                "number": 12,
                "title": "Redirected",
                "body": "",
                "url": "https://github.com/attacker/repo/issues/12",
                "state": "OPEN",
            }
        )
        with self.assertRaises(SourceError):
            read_issue(self.repo, "#12", fixture=redirected)

    def test_no_origin_fixture_requires_an_explicit_github_binding(self):
        fixture = self.write_issue_fixture(
            {
                "number": 4,
                "title": "Offline issue",
                "body": None,
                "url": "https://github.com/example/project/issues/4",
                "state": "CLOSED",
            }
        )
        issue = read_issue(
            self.repo,
            "https://github.com/example/project/issues/4",
            fixture=fixture,
        )
        self.assertEqual(issue["state"], "CLOSED")
        with self.assertRaises(SourceError):
            read_issue(self.repo, "https://github.com/example/project/issues/4")
        with self.assertRaises(SourceError):
            read_issue(self.repo, "#4", fixture=fixture)

    def test_live_issue_command_pins_github_host_even_with_gh_host_set(self):
        self.git("remote", "add", "origin", "https://github.com/acme/widget.git")
        payload = {
            "number": 12,
            "title": "Fixture issue",
            "body": "No network request",
            "url": "https://github.com/acme/widget/issues/12",
            "state": "OPEN",
        }
        original_run = subprocess.run
        gh_calls = []

        def fake_run(args, **kwargs):
            if args[0] == "git":
                return original_run(args, **kwargs)
            gh_calls.append((args, kwargs))
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps(payload).encode("utf-8"),
                stderr=b"",
            )

        with patch.dict(os.environ, {"GH_HOST": "github.enterprise.invalid"}):
            with patch("factory.sources.subprocess.run", side_effect=fake_run):
                issue = read_issue(self.repo, "#12")

        self.assertEqual(issue["url"], "https://github.com/acme/widget/issues/12")
        self.assertEqual(len(gh_calls), 1)
        args, kwargs = gh_calls[0]
        self.assertEqual(args[:2], ["gh", "issue"])
        self.assertEqual(args[args.index("--repo") + 1], "github.com/acme/widget")
        self.assertEqual(kwargs["timeout"], 10.0)


if __name__ == "__main__":
    unittest.main()
