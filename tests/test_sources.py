import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.sources import (
    Repository,
    SourceError,
    analyze,
    build_graph,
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
        hit = query_graph(graph, "helper")
        self.assertTrue(any(item["node"]["path"] == "src/pkg/helper.py" for item in hit["hits"]))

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
