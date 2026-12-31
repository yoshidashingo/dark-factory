"""Committed media files are reported as unread and do not stop unrelated changes."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, risk, sources
from factory.sources import Repository
from factory.workflow import Factory
from test_change_risk import _digest
from test_workflow import FixtureAgents, WorkflowTests, recipe

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 8
SAMPLES = {
    "logo.png": PNG,
    "photo.JPG": b"\xff\xd8\xff\xe0\0\x10JFIF\0",
    "spinner.gif": b"GIF89a\x01\0\x01\0",
    "hero.webp": b"RIFF\x04\0\0\0WEBP",
    "favicon.ico": b"\0\0\x01\0\x01\0",
    "font.woff": b"wOFF\0\x01\0\0",
    "font.woff2": b"wOF2\0\x01\0\0",
    "font.ttf": b"\0\x01\0\0\0\x0c",
    "font.otf": b"OTTO\0\x0b",
    "manual.pdf": b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n\0",
}


class MediaRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.email", "media@example.invalid")
        self.git("config", "user.name", "Media Test")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def commit(self, files: dict[str, bytes]) -> None:
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "files")
        self.repo = Repository(self.root)
        self.analysis = sources.analyze(self.repo, self.repo.revision)

    def reasons(self) -> dict[str, str]:
        return {item["path"]: item["reason"] for item in self.analysis["summary"]["omission_details"]}

    def assess(self, edits: list[dict]) -> dict:
        graph = sources.build_graph(self.analysis)
        return risk.assess_change_risk(
            graph, self.analysis, edits, repo=self.repo, base_revision=self.repo.revision,
            graph_digest=_digest(graph), edit_digest=_digest(edits), recipe_digest="b" * 64,
        )

    def test_images_fonts_and_pdf_are_listed_as_media(self) -> None:
        self.commit({**SAMPLES, "app.py": b"X = 1\n"})

        self.assertEqual(self.reasons(), {name: "media_asset" for name in SAMPLES})
        self.assertEqual([item["path"] for item in self.analysis["files"]], ["app.py"])
        unread = sources.unread_media(self.analysis)
        self.assertEqual(unread["count"], len(SAMPLES))
        self.assertEqual(unread["paths"], sorted(SAMPLES))
        self.assertFalse(unread["paths_truncated"])

    def test_large_image_is_media_and_does_not_use_the_text_budget(self) -> None:
        big = PNG + b"\0" * sources.MAX_BLOB_BYTES
        self.commit({"big.png": big, "z.py": b"X = 1\n"})
        self.assertEqual(self.reasons(), {"big.png": "media_asset"})
        self.assertEqual(self.analysis["summary"]["scanned_blob_bytes"], 6)

        with patch.object(sources, "MAX_MEDIA_BYTES", len(big) - 1):
            limited = sources.analyze(self.repo, self.repo.revision)
        self.assertEqual(limited["summary"]["omissions"], {"blob_size_limit": 1})

    def test_large_readable_text_behind_a_media_signature_is_not_media(self) -> None:
        script = b"GIF89a=1\nimport app\n" + b"#" * sources.MAX_BLOB_BYTES
        self.commit({"tool.gif": script})

        self.assertEqual(self.reasons(), {"tool.gif": "blob_size_limit"})

    def test_script_behind_a_media_signature_is_not_media(self) -> None:
        self.commit({"app.py": b"X = 1\n", "run.gif": b"GIF89a=1\n#\xff\nimport app\n"})

        self.assertEqual(self.reasons(), {"run.gif": "non_utf8_text"})
        report = self.assess([{"path": "app.py", "content": "X = 2\n"}])
        self.assertEqual(report["band"], "unknown")

    def test_rejected_media_reads_count_against_the_budget(self) -> None:
        self.commit({f"{n}.png": b"x" * 20 for n in range(4)})
        real = sources.git_run
        reads = []

        def counting(root, *args, **kwargs):
            if args[:2] == ("cat-file", "blob"):
                reads.append(args[2])
            return real(root, *args, **kwargs)

        with patch.object(sources, "MAX_MEDIA_BYTES", 20), patch.object(sources, "MAX_BLOB_BYTES", 10), \
                patch.object(sources, "git_run", counting):
            sources.analyze(self.repo, self.repo.revision)

        self.assertEqual(len(reads), 1)

    def test_secret_shaped_names_are_not_listed(self) -> None:
        name = "gh" + "p_" + "A" * 36 + ".png"
        self.commit({name: PNG})

        self.assertEqual(
            sources.unread_media(self.analysis), {"count": 1, "paths": [], "paths_truncated": True}
        )

    def test_name_alone_or_archive_content_is_not_media(self) -> None:
        self.commit({
            "fake.png": b"\x7fELF\0\0",
            "module.so": b"\x7fELF\0\0",
            "data.db": PNG,
            "archive.png": PNG + b"PK\x05\x06" + b"\0" * 18,
            "text.pdf": b"%PDF-1.7\nplain\n",
        })

        self.assertEqual(
            self.reasons(),
            {"fake.png": "binary", "module.so": "binary", "data.db": "binary", "archive.png": "binary"},
        )
        self.assertEqual([item["path"] for item in self.analysis["files"]], ["text.pdf"])

    def test_unchanged_media_does_not_make_a_change_unknown(self) -> None:
        self.commit({"src/app.py": b"X = 1\n", "static/logo.png": PNG})
        report = self.assess([{"path": "src/app.py", "content": "X = 2\n"}])

        self.assertEqual(report["band"], "medium")
        self.assertEqual(report["omissions"], [])
        self.assertEqual(report["affected_paths"], ["src/app.py"])

    def test_unreadable_non_media_file_still_stops_the_change(self) -> None:
        self.commit({"app.js": b"let x = 1\n", "logo.png": PNG, "lib.so": b"\x7fELF\0"})
        report = self.assess([{"path": "app.js", "content": "let x = 2\n"}])

        self.assertEqual(report["band"], "unknown")
        self.assertEqual(report["omissions"][0]["paths"], ["lib.so"])

    def test_replacing_or_deleting_unseen_media_stays_unknown(self) -> None:
        self.commit({"app.py": b"X = 1\n", "logo.png": PNG})
        for content in (None, "not an image\n"):
            with self.subTest(content=content):
                report = self.assess([{"path": "logo.png", "content": content}])
                self.assertEqual(report["band"], "unknown")
                self.assertEqual(report["omissions"][0]["paths"], ["logo.png"])


class _Agents(FixtureAgents):
    def respond(self, stage, role, instructions, data, schema):
        assert "logo.png" not in str(data.get("source_files", ""))
        return super().respond(stage, role, instructions, data, schema)


class MediaWorkflowTests(WorkflowTests):
    def test_run_with_a_committed_image_completes_and_status_names_it(self) -> None:
        (self.repo_root / "logo.png").write_bytes(PNG)
        self.git("add", "logo.png")
        self.git("commit", "-q", "-m", "add logo")
        self.repo = Repository(self.repo_root)
        factory = Factory(self.repo, _Agents(), recipe())
        run = factory.new_run()
        for stage in ("analyze", "graph"):
            factory.run_stage(run, stage)
        self.write_issue()
        factory.bind_issue(run, "example/project#7", self.fixture)
        factory.triage_issue_intake(run)
        for stage in ("requirements", "spec", "implement", "preview", "verify", "report"):
            factory.run_stage(run, stage)

        status = factory.status(run)
        expected = {"count": 1, "paths": ["logo.png"], "paths_truncated": False}
        self.assertEqual(status["stages"]["analyze"]["unread_media"], expected)
        self.assertEqual(cli._safe_status(status)["stages"]["analyze"]["unread_media"], expected)
        self.assertEqual(status["stages"]["implement"]["change_risk"]["omissions"], [])

    def test_status_names_the_unreadable_file_that_stopped_the_change(self) -> None:
        (self.repo_root / "lib.so").write_bytes(b"\x7fELF\0")
        self.git("add", "lib.so")
        self.git("commit", "-q", "-m", "add library")
        self.repo = Repository(self.repo_root)
        factory = Factory(self.repo, _Agents(), recipe())
        run = factory.new_run()
        for stage in ("analyze", "graph"):
            factory.run_stage(run, stage)
        self.write_issue()
        factory.bind_issue(run, "example/project#7", self.fixture)
        factory.triage_issue_intake(run)
        for stage in ("requirements", "spec", "implement"):
            factory.run_stage(run, stage)

        risk_status = cli._safe_status(factory.status(run))["stages"]["implement"]["change_risk"]
        self.assertEqual(risk_status["band"], "unknown")
        self.assertEqual(risk_status["omissions"][0]["paths"], ["lib.so"])


# Run only the media test above, not every inherited workflow test.
for _name in dir(WorkflowTests):
    if _name.startswith("test_"):
        setattr(MediaWorkflowTests, _name, None)
del WorkflowTests


if __name__ == "__main__":
    unittest.main()
