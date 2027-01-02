import json
import os
import shutil
import subprocess
import tempfile
import time
import tokenize
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import knowledge, sources
from factory.sources import (
    CorruptGitHead,
    GRAPH_FULL_IMPORT_SCHEMA_VERSION,
    GRAPH_SCHEMA_VERSION,
    InitialCommitRequired,
    NotGitRepository,
    Repository,
    SourceError,
    UnbornBranchNeedsReview,
    analyze,
    build_file_graph,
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

    def test_secret_locations_use_pinned_first_match_without_changing_analysis(self):
        quoted = "to" + "ken: 'replacement'"
        header = "-----BEGIN " + "PRIVATE KEY-----"
        shaped = "ghp_" + "A" * 31
        placeholder = "to" + "ken: 'placeholder'"
        self.assertFalse(sources._contains_obvious_secret(placeholder))
        self.write("a.js", placeholder + "\r\n日本🙂 {\"token\" :\r\n  'replacement'}\r\n" + header)
        self.write("b.txt", "x" * (sources.MAX_EXCERPT_CHARS + 1) + "\n" + shaped + "\n" + quoted)
        self.write("c.txt", " \t" + header)
        self.write("d.txt", "\n" + quoted)
        self.write("e.pem", shaped)
        self.write("f.txt", placeholder)
        self.commit_all()
        self.write("a.js", "changed in working copy")
        paths, locations = [], {}
        analysis = analyze(self.repo, "HEAD", sensitive_paths=paths, sensitive_locations=locations)
        self.assertEqual(analysis, analyze(self.repo, "HEAD"))
        self.assertEqual(paths, [
            (name, "obvious_secret_content") for name in ("a.js", "b.txt", "c.txt", "d.txt")
        ] + [("e.pem", "sensitive_name")])
        self.assertEqual(locations, {
            "a.js": (2, 6, "quoted_credential"),
            "b.txt": (2, 1, "recognizable_token"),
            "c.txt": (1, 3, "private_key_header"),
            "d.txt": (2, 1, "quoted_credential"),
        })
        for text in (shaped, header, "replacement", "quoted_credential", "sensitive_locations"):
            self.assertNotIn(text, json.dumps(analysis))

    def test_issue259_auth_words_alone_do_not_hold_back_program_source(self):
        for path in (
            "src/auth/token.ts", "test/token.test.ts", "app/password_reset.py", "ui/Tokens.TSX",
            "web/reset-password.scss", "pkg/passwd.go",
        ):
            with self.subTest(path=path):
                self.assertFalse(sources._is_sensitive_path(path))
        for path in (
            "token", "token.json", "password.txt", "tokens.yaml", "passwd", "deploy/token.sh",
            "docs/password.md", "config/token.toml", "token.ini", ".token", "src/secret.ts",
            "secret_token.ts", "token_secret.ts", "token.secrets.py", "src/credentials.js",
            "password-credential.java", "secrets/token.ts", "token.env", "token.pem",
        ):
            with self.subTest(path=path):
                self.assertTrue(sources._is_sensitive_path(path))

    def test_issue259_analyze_reads_source_named_token_and_still_checks_its_content(self):
        self.write("src/token.ts", "export const readToken = (header: string) => header.slice(7);\n")
        self.write("src/password.ts", "const password = " + "'synthetic-value-123';\n")
        self.commit_all()
        paths = []
        analysis = analyze(self.repo, "HEAD", sensitive_paths=paths)
        self.assertIn("src/token.ts", [item["path"] for item in analysis["files"]])
        self.assertEqual(paths, [("src/password.ts", "obvious_secret_content")])
        self.assertNotIn("synthetic-value-123", json.dumps(analysis))

    def test_issue259_token_named_source_gets_a_stricter_assignment_check(self):
        value = "synthetic" + "-value-123"
        held = (
            f'const apiToken = "{value}";', f'password: string = "{value}";', f'apiToken := "{value}"',
            f"var dbPassword string = '{value}'", f"API_KEY = b'{value}'", f'{{ "clientSecret": "{value}" }}',
            f"process.env['AUTH_TOKEN'] = `{value}`;", f"'password_confirm' => '{value}'",
        )
        passed = (
            'const token = /^Bearer (.+)$/i.exec(header ?? "")?.[1];',
            'if (typeof sub !== "string") throw new Error("token subject");',
            'if (typeof token === "undefined") return;', 'const tokenType: "Bearer" = kind;',
            'const tokenUrl = `${base}/oauth`;', 'apiToken = "changeme"', 'passwordHint = "use a long one"',
        )
        for text in held:
            with self.subTest(text=text):
                self.assertTrue(sources._contains_obvious_secret(text, "src/auth/token.ts"))
        for text in passed:
            with self.subTest(text=text):
                self.assertFalse(sources._contains_obvious_secret(text, "src/auth/token.ts"))
        # Other files are judged as before.
        self.assertFalse(sources._contains_obvious_secret(held[0], "src/auth/session.ts"))
        self.assertFalse(sources._contains_obvious_secret(held[0]))
        for index, text in enumerate(held[:3]):
            self.write(f"src/{index}/token.ts", text + "\n")
        self.write("src/token.ts", "\n".join(passed[:2]) + "\n")
        self.commit_all()
        paths = []
        analysis = analyze(self.repo, "HEAD", sensitive_paths=paths)
        self.assertEqual(paths, [(f"src/{index}/token.ts", "obvious_secret_content") for index in range(3)])
        self.assertIn("src/token.ts", [item["path"] for item in analysis["files"]])
        with self.assertRaisesRegex(SourceError, "secret pattern"):
            sources.read_pinned_blob(self.repo, analysis["revision"], "src/0/token.ts")

    def test_issue259_stricter_check_covers_fallbacks_and_defines_and_passes_names(self):
        value = "Zq81hd" + "Ke92LmXa"
        held = (
            f'const apiToken = process.env.API_TOKEN || "{value}";',
            f'const apiToken = process.env.API_TOKEN ?? "{value}";',
            f'password = os.environ.get("DB_PASSWORD") or "{value}"',
            f'apiToken =\n  process.env["A"] ||\n  "{value}"', f'#define API_TOKEN "{value}"',
        )
        passed = (
            'passwordError = "パスワードが違います。"', 'ACCESS_TOKEN_FIELD = "access_token"',
            'const tokenUrl = "/oauth/token";', 'passwordAutocomplete: "current-password",',
            f'if (token === other || "{value}") return;', f'const token = read(); log(x || "{value}");',
            f'{{ token: userToken, label: name || "{value}" }}',
        )
        for text in held:
            with self.subTest(text=text):
                self.assertTrue(sources._contains_obvious_secret(text, "src/token.ts"))
        for text in passed:
            with self.subTest(text=text):
                self.assertFalse(sources._contains_obvious_secret(text, "src/token.ts"))
        long = value * 1_000
        for text in (f'const apiToken = "{long}";', f'apiToken = env || "{long}${{"', f'#define API_TOKEN "{long}"'):
            with self.subTest(length=len(text)):
                self.assertEqual(sources._contains_obvious_secret(text, "src/token.ts"), "${" not in text)
        # The older check for every file is not weakened.
        self.assertTrue(sources._contains_obvious_secret('password = "current-password"'))
        self.assertTrue(sources._contains_obvious_secret('password = "current-password"', "src/token.ts"))

    def test_issue259_stricter_check_is_quick_on_adversarial_text(self):
        size = 1 << 20
        for head, unit in (
            ("token:", " "), ("token:", "\t"), ("token", " "), ("", "token"), ("", "token "),
            ("", "token="), ("", "token:"), ("token=", "||"), ("", "token=||"), ("", "token = a or "),
            ("token=", "(a)"), ("#define token", " "), ("", 'token="'), ("token:a", " "),
            ("", "token=" + " " * 320 + "x\n"), ("", "token:" + " " * 320 + "x\n"),
            ("", "token=a" + " " * 320 + "x\n"), ("", "token=||" + " " * 320 + "x\n"),
            ("", "token" + " " * 320 + "x\n"), ("", "token=" + "\n" * 320 + "x"), ("token=\"", "a$"),
        ):
            text = head + unit * (size // len(unit))
            with self.subTest(head=head, unit=unit):
                started = time.monotonic()
                sources._auth_source_credential(text)
                self.assertLess(time.monotonic() - started, 15)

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

    PADDING = "# " + "p" * 4_100 + "\n"

    def large_python_analysis(self, files):
        self.write("pkg/__init__.py", "")
        self.write("pkg/dep.py", "VALUE = 1\n")
        for path, content in files.items():
            self.write(path, content)
        self.commit_all()
        return analyze(self.repo, "HEAD")

    @staticmethod
    def entry(analysis, path):
        return next(item for item in analysis["files"] if item["path"] == path)

    @staticmethod
    def evidence(graph, path):
        return [
            (edge["kind"], edge["target"], edge["evidence"]["line"], edge["evidence"]["text"])
            for edge in graph["edges"] if edge["evidence"]["path"] == path
        ]

    @staticmethod
    def without_full_imports(analysis):
        return {**analysis, "files": [
            {key: value for key, value in item.items() if key != "python_imports"}
            for item in analysis["files"]
        ]}

    def test_imports_past_the_excerpt_limit_keep_their_line_and_text(self):
        head = "def noop():\n    return None\n" + self.PADDING
        analysis = self.large_python_analysis({
            "app.py": head + "import pkg.dep\n",
            "pkg/relative.py": head + "from . import dep\n",
            "tests/test_dep.py": head + "from pkg.dep import VALUE\n",
            "multi.py": head + "from pkg import (\n    dep,\n)\n",
        })
        graph = build_graph(analysis)

        self.assertEqual(graph["schema_version"], GRAPH_FULL_IMPORT_SCHEMA_VERSION)
        dep = "file:pkg/dep.py"
        self.assertEqual(self.evidence(graph, "app.py"), [("imports", dep, 4, "import pkg.dep")])
        self.assertIn(("imports", dep, 4, "from . import dep"), self.evidence(graph, "pkg/relative.py"))
        self.assertEqual(
            self.evidence(graph, "tests/test_dep.py"), [("tests", dep, 4, "from pkg.dep import VALUE")]
        )
        self.assertIn(("imports", dep, 4, "from pkg import dep"), self.evidence(graph, "multi.py"))
        self.assertEqual(graph["summary"]["python_omissions"]["total"], 0)
        app = self.entry(analysis, "app.py")
        self.assertEqual(app["excerpt"], (head + "import pkg.dep\n")[:4_000])
        self.assertEqual(app["excerpt_lines"], app["excerpt"].count("\n") + 1)
        self.assertNotIn("python_imports", self.entry(analysis, "pkg/dep.py"))
        hit = query_graph(graph, "app.py")
        self.assertEqual(hit["graph_schema_version"], GRAPH_FULL_IMPORT_SCHEMA_VERSION)

    def test_imports_past_the_excerpt_limit_count_cr_lines_and_cross_the_cut(self):
        filler = "x = 1\r\n" * 700
        statement = "import pkg.dep"
        straddling = "#" * (4_000 - 8) + "\n" + statement + "\n"
        analysis = self.large_python_analysis({
            "crlf.py": filler + statement + "\r\n",
            "cr.py": filler.replace("\r\n", "\r") + statement + "\r",
            "straddle.py": straddling,
        })
        graph = build_graph(analysis)

        for path, line in (("crlf.py", 701), ("cr.py", 701), ("straddle.py", 2)):
            with self.subTest(path=path):
                self.assertEqual(
                    self.evidence(graph, path), [("imports", "file:pkg/dep.py", line, statement)]
                )
        self.assertNotIn(statement, self.entry(analysis, "straddle.py")["excerpt"])

    def test_only_resolvable_import_facts_and_names_are_stored(self):
        analysis = self.large_python_analysis({
            "app.py": self.PADDING + "import os, pkg.dep\nfrom pkg import dep, absent\nfrom nowhere import x\n",
            "plain.py": self.PADDING + "import os\n",
        })
        record = self.entry(analysis, "app.py")["python_imports"]
        self.assertEqual(
            [(fact["module"], fact["names"], fact["line"]) for fact in record["facts"]],
            [("pkg.dep", ["pkg.dep"], 2), ("pkg", ["dep"], 3)],
        )
        self.assertEqual(self.entry(analysis, "plain.py")["python_imports"], {"line_count": 3, "facts": []})
        self.assertEqual(build_graph(analysis)["summary"]["python_omissions"]["total"], 0)

    def test_secret_past_the_excerpt_limit_still_omits_the_file(self):
        analysis = self.large_python_analysis(
            {"app.py": self.PADDING + 'import pkg.dep\npass' + 'word = "hunter2-hunter2"\n'}
        )
        self.assertNotIn("app.py", {item["path"] for item in analysis["files"]})
        self.assertEqual(analysis["summary"]["omissions"]["obvious_secret_content"], 1)

    def test_unreadable_or_over_limit_imports_give_a_reason_and_no_partial_edges(self):
        names = ", ".join(f"dep as d{index}" for index in range(257))
        analysis = self.large_python_analysis({
            "broken.py": self.PADDING + "import pkg.dep\ndef (:\n",
            "deep.py": self.PADDING + "import pkg.dep\nx = " + "a" + ".b" * 3_000 + "\n",
            "nested.py": self.PADDING + "import pkg.dep\nx = " + "[" * 80 + "]" * 80 + "\n",
            "names.py": self.PADDING + f"import pkg.dep\nfrom pkg import {names}\n",
            "facts.py": self.PADDING + "import pkg.dep\n" * 257,
        })
        graph = build_graph(analysis)

        expected = {
            "broken.py": "python_syntax_error",
            "deep.py": "python_ast_resource_limit",
            "nested.py": "python_ast_depth_limit",
            "names.py": "python_import_limit",
            "facts.py": "python_import_limit",
        }
        self.assertEqual(
            {item["path"]: item["reason"] for item in graph["summary"]["python_omissions"]["details"]},
            expected,
        )
        for path, reason in expected.items():
            with self.subTest(path=path):
                self.assertEqual(self.entry(analysis, path)["python_imports"]["omission"], reason)
                self.assertEqual(self.evidence(graph, path), [])

    def test_analysis_wide_import_caps_omit_later_files_by_path(self):
        files = {name: self.PADDING + "import pkg.dep\n" for name in ("a.py", "b.py")}
        self.large_python_analysis(files)
        one = len(json.dumps(
            self.entry(analyze(self.repo, "HEAD"), "a.py")["python_imports"]["facts"],
            sort_keys=True, separators=(",", ":"),
        ))
        for name, value in (("MAX_IMPORT_FACTS_TOTAL", 1), ("MAX_IMPORT_FACT_BYTES", one)):
            with self.subTest(cap=name), patch(f"factory.sources.{name}", value):
                analysis = analyze(self.repo, "HEAD")
                self.assertIn("facts", self.entry(analysis, "a.py")["python_imports"])
                self.assertEqual(
                    self.entry(analysis, "b.py")["python_imports"]["omission"], "python_import_limit"
                )
                self.assertEqual(self.evidence(build_graph(analysis), "b.py"), [])

    def test_files_with_an_oversized_line_or_f_string_are_not_parsed(self):
        head = self.PADDING + "import pkg.dep\n"
        long_line = "x = [" + "1," * 4_100 + "1]\n"
        files = {
            "lf.py": head + long_line,
            "cr.py": (head + long_line).replace("\n", "\r"),
            # str.splitlines() would call these short lines; the parser does not.
            "formfeed.py": head + "x = [" + "1,\x0c" * 2_800 + "1]\n",
        }
        self.write("pkg/__init__.py", "")
        self.write("pkg/dep.py", "VALUE = 1\n")
        for path, content in files.items():
            self.write(path, content)
        self.commit_all()
        unexpected = AssertionError("an oversized file was parsed")
        with patch("factory.sources.tokenize.generate_tokens", side_effect=unexpected), \
                patch("factory.sources.ast.parse", side_effect=unexpected):
            analysis = analyze(self.repo, "HEAD")
        for path in files:
            with self.subTest(path=path):
                self.assertEqual(
                    self.entry(analysis, path)["python_imports"]["omission"], "python_import_size_limit"
                )
        self.assertEqual(
            build_graph(analysis)["summary"]["python_omissions"]["counts"], {"python_import_size_limit": 3}
        )

        # A long multi-line f-string is slow in ast.parse even with short lines.
        analysis = self.large_python_analysis(
            {"fstring.py": head + 'x = f"""\n' + "{pkg}\n" * 12_000 + '"""\n'}
        )
        self.assertEqual(
            self.entry(analysis, "fstring.py")["python_imports"]["omission"], "python_import_size_limit"
        )

    def test_only_the_literal_prefix_makes_a_long_string_an_f_string(self):
        # A backslash-continued literal keeps every line within the line bound.
        body = ("f" * 4_000 + "\\\n") * 20
        analysis = self.large_python_analysis({
            "plain.py": self.PADDING + f"import pkg.dep\nx = '{body}'\n",
            "bytes.py": self.PADDING + f'import pkg.dep\nx = rb"{body}"\n',
            "triple.py": self.PADDING + f'import pkg.dep\nx = """{body}"""\n',
            "formatted.py": self.PADDING + f"import pkg.dep\nx = Rf'{body}'\n",
        })
        for path in ("plain.py", "bytes.py", "triple.py"):
            with self.subTest(path=path):
                self.assertEqual(len(self.entry(analysis, path)["python_imports"].get("facts", ())), 1)
        self.assertEqual(
            self.entry(analysis, "formatted.py")["python_imports"].get("omission"),
            "python_import_size_limit",
        )

    def test_every_python_parse_applies_the_line_and_f_string_bounds(self):
        unexpected = AssertionError("an oversized source was parsed")
        with patch("factory.sources.tokenize.generate_tokens", side_effect=unexpected), \
                patch("factory.sources.ast.parse", side_effect=unexpected):
            self.assertEqual(
                sources.parse_python_ast("x = [" + "1," * 4_100 + "]\n", "a.py"),
                (None, None, "python_import_size_limit"),
            )
        with patch("factory.sources.ast.parse", side_effect=unexpected):
            self.assertEqual(
                sources.parse_python_ast('x = f"""\n' + "{a}\n" * 17_000 + '"""\n', "a.py"),
                (None, None, "python_import_size_limit"),
            )

    def test_the_f_string_bound_follows_every_literal_prefix(self):
        for prefix in ("", "r", "u", "b", "B", "rb", "Br", "f", "F", "fr", "rf", "Rf", "fR", "FR"):
            for quote in ("'", '"', "'''", '"""'):
                formatted = "f" in prefix.lower()
                with self.subTest(prefix=prefix, quote=quote):
                    self.assertEqual(
                        sources._python_ast_preflight(
                            f"x = {prefix}{quote}{'f' * 40}{quote}\n", max_fstring_chars=20
                        ),
                        "python_import_size_limit" if formatted else None,
                    )

    def test_characters_the_parser_keeps_in_a_line_do_not_hide_a_long_f_string(self):
        # str.splitlines() breaks on these; the parser does not.
        head = self.PADDING + "import pkg.dep\n"
        tail = 'x = f"""\n' + "{pkg}\n" * 12_000 + '"""\n'
        files = {
            f"{name}.py": head + f'y = "{char}"\n' + tail
            for name, char in (("nel", "\x85"), ("formfeed", "\x0c"), ("separator", "\u2028"))
        }
        # Here the second piece would open a string that swallows the f-string.
        files["swallow.py"] = head + 'y = "\x0c""" \x0c"\n' + tail
        self.write("pkg/__init__.py", "")
        self.write("pkg/dep.py", "VALUE = 1\n")
        for path, content in files.items():
            self.write(path, content)
        self.commit_all()
        with patch("factory.sources.ast.parse", side_effect=AssertionError("parsed")):
            analysis = analyze(self.repo, "HEAD")
        for path in files:
            with self.subTest(path=path):
                self.assertIn(
                    self.entry(analysis, path)["python_imports"].get("omission"),
                    {"python_import_size_limit", "python_syntax_error"},
                )

    def test_a_tokenizer_failure_records_an_omission_without_parsing(self):
        for name, error in (("system", SystemError), ("token", tokenize.TokenError)):
            with self.subTest(error=name), \
                    patch("factory.sources.tokenize.generate_tokens", side_effect=error("x")), \
                    patch("factory.sources.ast.parse", side_effect=AssertionError("parsed")):
                analysis = self.large_python_analysis({"app.py": self.PADDING + "import pkg.dep\n"}) \
                    if name == "system" else analyze(self.repo, "HEAD")
                self.assertEqual(
                    self.entry(analysis, "app.py")["python_imports"]["omission"], "python_syntax_error"
                )

    def test_source_that_crashes_the_313_tokenizer_is_omitted(self):
        analysis = self.large_python_analysis({"app.py": "# pad\n" * 900 + ')!\r f"\ufeff{): '})
        self.assertEqual(
            self.entry(analysis, "app.py")["python_imports"]["omission"], "python_syntax_error"
        )
        build_graph(analysis)

    def test_the_line_bound_and_the_total_parse_bound_keep_earlier_files(self):
        longest = "#" * 8_192 + "\r\n"
        files = {name: self.PADDING + longest + "import pkg.dep\n" for name in ("a.py", "b.py")}
        self.large_python_analysis(files)
        with patch("factory.sources.MAX_IMPORT_PARSE_CHARS", len(files["a.py"])):
            analysis = analyze(self.repo, "HEAD")
        self.assertEqual(len(self.entry(analysis, "a.py")["python_imports"]["facts"]), 1)
        self.assertEqual(
            self.entry(analysis, "b.py")["python_imports"]["omission"], "python_import_size_limit"
        )

    def test_import_evidence_holds_only_the_import_statement(self):
        tail = "  # password: hunter2hunter2"
        analysis = self.large_python_analysis({
            "app.py": self.PADDING
            + f"import pkg.dep{tail}\n"
            + "api_key = unquotedvalue12345; from pkg import dep as d, absent\n"
            + f"from .pkg.dep import (  {tail}\n    VALUE,\n)\n",
        })
        graph = build_graph(analysis)

        self.assertEqual(
            sorted({(line, text) for _, _, line, text in self.evidence(graph, "app.py")}),
            [
                (2, "import pkg.dep"),
                (3, "from pkg import dep, absent"),
                (4, "from .pkg.dep import VALUE"),
            ],
        )
        persisted = json.dumps([analysis, graph])
        for leaked in ("hunter2", "unquotedvalue"):
            self.assertNotIn(leaked, persisted)

    def test_graph_rejects_malformed_full_import_evidence(self):
        analysis = self.large_python_analysis({"app.py": self.PADDING + "import pkg.dep\n"})
        record = self.entry(analysis, "app.py")["python_imports"]
        fact = record["facts"][0]
        bad_records = [
            None,
            {"line_count": record["line_count"]},
            {**record, "extra": 1},
            {**record, "line_count": 0},
            {**record, "line_count": 10_000_000},
            {**record, "line_count": True},
            {"line_count": record["line_count"], "omission": "python_other"},
            {**record, "facts": [{**fact, "line": record["line_count"] + 1}]},
            {**record, "facts": [{**fact, "text": "x" * 501}]},
            {**record, "facts": [{**fact, "module": None}]},
            {**record, "facts": [{**fact, "kind": []}]},
            {**record, "facts": [{**fact, "names": ["a"] * 257}]},
            {**record, "facts": [{key: value for key, value in fact.items() if key != "text"}]},
            {**record, "facts": [fact] * 257},
        ]
        for bad in bad_records:
            with self.subTest(bad=str(bad)[:80]), self.assertRaises(SourceError):
                build_graph({**analysis, "files": [
                    {**item, "python_imports": bad} if item["path"] == "app.py" else item
                    for item in analysis["files"]
                ]})
        with self.assertRaises(SourceError):
            build_graph({**analysis, "files": [
                {**item, "python_imports": record} if item["path"] == "pkg/dep.py" else item
                for item in analysis["files"]
            ]})

    def test_graph_load_applies_the_import_fact_byte_limit_that_analyze_applies(self):
        # "plain.py" has no resolvable import: its empty list still costs two bytes.
        analysis = self.large_python_analysis({
            "app.py": self.PADDING + "import pkg.dep\n",
            "plain.py": self.PADDING + "import os\n",
        })
        records = [self.entry(analysis, path)["python_imports"] for path in ("app.py", "plain.py")]
        total = sum(
            len(json.dumps(
                record["facts"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"))
            for record in records
        )
        self.assertEqual(records[1]["facts"], [])
        with patch("factory.sources.MAX_IMPORT_FACT_BYTES", total):
            self.assertEqual(analyze(self.repo, "HEAD")["files"], analysis["files"])
            self.assertEqual(build_graph(analysis)["schema_version"], GRAPH_FULL_IMPORT_SCHEMA_VERSION)
        with patch("factory.sources.MAX_IMPORT_FACT_BYTES", total - 1):
            self.assertEqual(
                self.entry(analyze(self.repo, "HEAD"), "plain.py")["python_imports"]["omission"],
                "python_import_limit",
            )
            with self.assertRaisesRegex(SourceError, "import fact limit"):
                build_graph(analysis)

    def test_graph_load_rejects_oversized_or_unencodable_stored_import_text(self):
        analysis = self.large_python_analysis({"app.py": self.PADDING + "import pkg.dep\n"})
        record = self.entry(analysis, "app.py")["python_imports"]
        fact = record["facts"][0]

        def with_facts(facts):
            return {**analysis, "files": [
                {**item, "python_imports": {**record, "facts": facts}}
                if item["path"] == "app.py" else item
                for item in analysis["files"]
            ]}

        # Each field is within its own bound; only the total is too large.
        large = {**fact, "names": ["n" * 500] * 256}
        with self.assertRaisesRegex(SourceError, "import fact limit"):
            build_file_graph(with_facts([large] * 20))
        for bad in (
            {**fact, "text": "\ud800"},
            {**fact, "module": "\ud800"},
            {**fact, "names": ["\ud800"]},
        ):
            with self.subTest(bad=repr(bad)), self.assertRaisesRegex(SourceError, "invalid Python import"):
                build_file_graph(with_facts([bad]))

    def test_analysis_without_full_imports_rebuilds_the_version_four_graph(self):
        analysis = self.large_python_analysis({"app.py": self.PADDING + "import pkg.dep\n"})
        graph = build_graph(self.without_full_imports(analysis))

        self.assertEqual(graph["schema_version"], GRAPH_SCHEMA_VERSION)
        self.assertEqual(self.evidence(graph, "app.py"), [])
        self.assertEqual(
            graph["summary"]["python_omissions"]["counts"], {"python_excerpt_truncated": 1}
        )
        small = analyze(self.repo, self.repo.revision)
        self.assertEqual(build_graph(small)["schema_version"], GRAPH_SCHEMA_VERSION)

    def test_edge_limit_keeps_every_edge_found_without_full_imports(self):
        analysis = self.large_python_analysis({
            "a_large.py": self.PADDING + "import pkg.dep\n",
            "z_small.py": "import pkg.dep\n",
            "z.md": "[dep](pkg/dep.py)\n",
        })
        with patch("factory.sources.MAX_GRAPH_EDGES", 2):
            old = build_graph(self.without_full_imports(analysis))
            new = build_graph(analysis)
        self.assertEqual(len(old["edges"]), 2)
        self.assertEqual(new["edges"], old["edges"])
        self.assertEqual(new["summary"]["omitted_edges"], 1)

    def test_version_five_graph_exports_and_replaces_a_committed_version_four_graph(self):
        analysis = self.large_python_analysis({"app.py": self.PADDING + "import pkg.dep\n"})
        run_id = "a" * 32
        producer = {"kind": "deterministic_source", "operation": "build_graph"}
        old = {**build_graph(self.without_full_imports(analysis)), "producer": producer}
        new = {**build_graph(analysis), "producer": producer}
        committed = self.root / "codekb/graphs/graph.json"
        for graph, version in ((old, GRAPH_SCHEMA_VERSION), (new, GRAPH_FULL_IMPORT_SCHEMA_VERSION)):
            exported = knowledge._safe_graph_export(graph, run_id)
            self.assertEqual(exported["graph_schema_version"], version)
            self.assertIn("symbol_graph", exported)
            knowledge.materialize_graph(self.root, run_id, graph)
            saved = knowledge._read_history(committed.read_bytes())
            self.assertEqual(saved["graph_schema_version"], version)
            self.git("commit", "-m", f"graph {version}")
        self.assertEqual(len(saved["edges"]), 1)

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
        self.assertEqual(self.repo.state_dir.name, ".git")
        self.assertEqual(self.repo.common_dir, (self.root / ".git").resolve())
        self.assertEqual(self.repo.state_dir, self.root.resolve() / "codekb/state/.git")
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
