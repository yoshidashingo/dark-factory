import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import sources
from factory.sources import Repository, SourceError, read_issue


class IssueContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repo_root = Path(self.temporary.name) / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Issue Contract Tests")
        (self.repo_root / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "fixture")
        self.repo = Repository(self.repo_root)
        self.fixture_path = Path(self.temporary.name) / "issue.json"

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "replace").strip()

    def write_fixture(self, payload):
        self.fixture_path.write_text(json.dumps(payload), encoding="utf-8")
        return self.fixture_path

    @staticmethod
    def valid_payload(**updates):
        payload = {
            "number": 9,
            "title": "Fixture title",
            "body": "Fixture body",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/9",
        }
        payload.update(updates)
        return payload

    def test_missing_fixture_is_rejected_without_live_github_fallback(self):
        real_run = sources.subprocess.run
        called = []

        def capture(argv, **kwargs):
            called.append(argv)
            return real_run(argv, **kwargs)

        with patch.object(sources.subprocess, "run", side_effect=capture):
            with self.assertRaisesRegex(SourceError, "fixture could not be read"):
                read_issue(self.repo, "example/repo#9", self.fixture_path)
        self.assertTrue(called)
        self.assertTrue(all(argv[0] == "git" for argv in called))

    def test_pull_request_url_in_an_issue_fixture_is_rejected(self):
        path = self.write_fixture(
            self.valid_payload(url="https://github.com/example/repo/pull/9")
        )
        real_run = sources.subprocess.run
        called = []

        def capture(argv, **kwargs):
            called.append(argv)
            return real_run(argv, **kwargs)

        with patch.object(sources.subprocess, "run", side_effect=capture):
            with self.assertRaisesRegex(SourceError, "must identify one GitHub issue"):
                read_issue(self.repo, "example/repo#9", path)
        self.assertTrue(all(argv[0] == "git" for argv in called))

    def test_missing_and_wrong_type_required_response_fields_are_rejected(self):
        invalid_payloads = (
            self.valid_payload_without("title"),
            self.valid_payload(title=["not a string"]),
            self.valid_payload(state=9),
            self.valid_payload(number=True),
        )
        real_run = sources.subprocess.run
        called: list[list[str]] = []

        def capture(argv, **kwargs):
            called.append(argv)
            return real_run(argv, **kwargs)

        with patch.object(sources.subprocess, "run", side_effect=capture):
            for index, payload in enumerate(invalid_payloads):
                with self.subTest(case=index):
                    path = self.write_fixture(payload)
                    with self.assertRaises(SourceError):
                        read_issue(self.repo, "example/repo#9", path)
        self.assertTrue(called)
        self.assertTrue(all(argv[0] == "git" for argv in called))

    def valid_payload_without(self, key):
        payload = self.valid_payload()
        del payload[key]
        return payload


if __name__ == "__main__":
    unittest.main()
