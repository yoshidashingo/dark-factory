"""Local Japanese domain workflow. Set FACTORY_BIN to exercise an installed launcher."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FACTORY = Path(os.environ.get("FACTORY_BIN", ROOT / "plugins/factory/launcher/factory"))

# Stands in for a person at a terminal: the prompt is shown on one pipe and the
# code is typed back on another. Everything else is the shipped CLI.
CONFIRMED_CLI = """
import os, re, sys, threading
sys.path.insert(0, sys.argv.pop(1))
from factory import cli
shown_path, reply = sys.argv.pop(1), sys.argv.pop(1)
typed_read, typed_write = os.pipe()
shown_read, shown_write = os.pipe()
def person():
    shown = b""
    while b"to cancel: " not in shown:
        shown += os.read(shown_read, 65536)
    open(shown_path, "wb").write(shown)
    code = re.search(rb"Type ([A-Z0-9]{6}) to confirm", shown.rsplit(b"end of content", 1)[-1])[1]
    os.write(typed_write, (code if reply == "code" else reply.encode()) + b"\\n")
cli._open_terminal = lambda: (typed_read, shown_write)
os.isatty = lambda _descriptor: True
threading.Thread(target=person, daemon=True).start()
sys.exit(cli.main(sys.argv[1:]))
"""


class DomainCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Factory Tests")
        self.git("config", "user.email", "factory-tests@example.invalid")
        (self.repo / "orders.txt").write_text("注文は顧客の購入依頼です。\n", encoding="utf-8")
        self.git("add", "orders.txt")
        self.git("commit", "-qm", "synthetic source")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def call(self, action, payload=None, *args, raw=None, success=True, reply=None):
        arguments = ["domain", action, "--repo", str(self.repo), *args]
        command = [str(FACTORY), *arguments]
        if reply is not None:
            self.shown = Path(self.temp.name) / ".git" / "shown"
            command = [sys.executable, "-c", CONFIRMED_CLI, str(FACTORY.resolve().parents[1]),
                       str(self.shown), reply, *arguments]
        data = raw if raw is not None else json.dumps(payload or {}, ensure_ascii=False).encode()
        # A new session has no controlling terminal, like a model-driven client.
        result = subprocess.run(command, input=data, capture_output=True, start_new_session=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0)
        # On an unsupported Python the version warning precedes the diagnostic.
        return json.loads(result.stderr[result.stderr.index(b"{"):])

    @staticmethod
    def order_plan():
        return [
            {"id": "issue-1", "title": "注文登録", "goal": "注文を登録する",
             "acceptance": ["注文が登録される"], "checks": ["登録結果を確認する"],
             "out_of_scope": ["取消"], "depends_on": []},
            {"id": "issue-2", "title": "結果表示", "goal": "注文の結果を表示する",
             "acceptance": ["登録結果が表示される"], "checks": ["表示結果を確認する"],
             "out_of_scope": ["取消"], "depends_on": ["issue-1"]},
        ]

    def link_plan(self, request):
        """Link each draft to the request item that ``grill`` identified."""
        requirements = self.call("grill", request)["requirements"]
        self.assertEqual([r["kind"] for r in requirements], ["change", "change"])
        for item, requirement in zip(request["plan"], requirements):
            item["covers"] = [requirement["id"]]

    def test_rejects_invalid_input_without_echoing_it(self):
        for raw in (b'{"request":"sensitive","request":"x"}', b'[]', b'{"x":NaN}',
                    b'\xff', b'x' * 65537):
            with self.subTest(raw_length=len(raw)):
                error = self.call("grill", raw=raw, success=False)
                self.assertEqual(error["error"], "domain_operation_failed")
                self.assertNotIn("sensitive", json.dumps(error))

    def test_knowledge_question_and_dependent_drafts(self):
        proposal = {
            "entries": [{"id": "order", "label": "注文", "context": "受注",
                         "kind": "term", "text": "顧客の購入依頼",
                         "evidence": {"path": "orders.txt", "start": 1, "end": 1,
                                      "quote": "注文は顧客の購入依頼です。"}}],
            "edges": [],
        }
        review = self.call("propose", proposal)
        digest = review["approval_digest"]
        self.call("apply", proposal, "--approve", "0" * 64, success=False)
        self.call("apply", proposal, "--approve", digest, reply="code")
        graph = self.call("show")
        self.assertIn("order", {n["id"] for n in graph["nodes"]})
        question = {"id": "scope", "question": "取消も対象ですか。",
                    "recommendation": "登録のみ", "options": ["登録のみ", "取消も含む"],
                    "depends_on": [], "context": "受注画面の範囲",
                    "tradeoff": "取消を含めると工数が増える",
                    "change_cost": "後からの変更は画面と検証に影響する"}
        request = {"request": "注文を登録する。\n注文の結果を表示する [depends: 1]",
                   "questions": [question], "plan": self.order_plan()}
        self.link_plan(request)
        first = self.call("grill", request)
        self.assertEqual(first["status"], "question")
        self.assertEqual(first["question"]["id"], "scope")
        request["answers"] = [{"question_id": "scope", "answer": "登録のみ"}]
        ready = self.call("grill", request)
        self.assertEqual(ready["status"], "ready")
        self.assertIn("knowledge_review", ready)
        split = self.call("split", request)
        self.assertEqual(split["status"], "proposed")
        self.assertEqual(len(split["issues"]), 2)
        self.assertEqual(split["issues"][1]["depends_on"], ["issue-1"])
        self.assertIn("order", split["issues"][0]["source_refs"])
        self.assertIn("登録のみ", split["issues"][0]["body"])

    def test_committed_glossary_to_reused_decision_and_local_drafts(self):
        (self.repo / "用語集.md").write_text("# 用語集\n- 注文: 顧客の購入依頼\n", encoding="utf-8")
        self.git("add", "用語集.md")
        self.git("commit", "-qm", "用語集")
        glossary = {"paths": ["用語集.md"]}
        review = self.call("propose", glossary)
        self.assertEqual(review["event"]["entries"][0]["label"], "注文")
        self.call("apply", glossary, "--approve", review["approval_digest"], reply="code")
        question = {"id": "scope", "question": "取消も対象ですか。",
                    "recommendation": "登録のみ", "options": ["登録のみ", "取消も含む"],
                    "depends_on": [], "context": "受注画面の範囲",
                    "tradeoff": "取消を含めると工数が増える",
                    "change_cost": "後からの変更は画面と検証に影響する"}
        request = {"request": "注文を登録する。\n注文の結果を表示する [depends: 1]",
                   "questions": [question], "plan": self.order_plan()}
        self.link_plan(request)
        self.assertEqual(self.call("grill", request)["status"], "question")
        answered = dict(request, answers=[{"question_id": "scope", "answer": "登録のみ"}])
        ready = self.call("grill", answered)
        self.assertEqual(ready["status"], "ready")
        proposal = ready["knowledge_proposal"]
        self.call("apply", proposal, "--approve", ready["knowledge_review"]["approval_digest"],
                  reply="code")
        reused = self.call("grill", request)
        self.assertEqual(reused["status"], "ready")
        self.assertEqual(reused["decisions"][0]["source"], "existing")
        split = self.call("split", request)
        self.assertEqual(split["status"], "proposed")
        self.assertEqual(split["issues"][1]["depends_on"], ["issue-1"])
        self.assertIn("登録のみ", split["issues"][0]["body"])
        self.assertTrue(any("用語集" in ref or ref.startswith("term-")
                            for ref in split["issues"][0]["source_refs"]))
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "codekb/domain/knowledge.json")

    def test_changed_evidence_cannot_be_approved(self):
        proposal = {"entries": [{"id": "order", "label": "注文", "context": "受注",
                                 "kind": "term", "text": "購入依頼",
                                 "evidence": {"user_quote": "注文は購入依頼です"}}], "edges": []}
        digest = self.call("propose", proposal)["approval_digest"]
        proposal["entries"][0]["text"] = "異なる定義"
        self.call("apply", proposal, "--approve", digest, success=False, reply="code")
        self.assertFalse(self.shown.exists(), "a stale digest must be refused before asking anyone")

    def knowledge_state(self):
        path = self.repo / "codekb/domain/knowledge.json"
        return (path.read_bytes() if path.exists() else None, self.git("status", "--porcelain"),
                self.git("ls-files", "--stage"))

    def test_output_is_utf8_whatever_the_console_code_page(self):
        environment = {**os.environ, "PYTHONIOENCODING": "cp1252"}
        for command in ([sys.executable, "-B", str(FACTORY)], [str(FACTORY)]):
            result = subprocess.run([*command, "domain", "propose", "--repo", str(self.repo)], env=environment,
                                    input=json.dumps({"entries": [{
                                        "id": "order", "label": "注文", "context": "受注", "kind": "term",
                                        "text": "購入依頼", "evidence": {"user_quote": "架空の発言"}}],
                                        "edges": []}).encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("購入依頼", result.stdout.decode("utf-8"))

    def test_launcher_and_repository_paths_may_hold_spaces_and_japanese(self):
        root = self.repo / "配布 確認"
        plugin = root / "プラグイン 本体"
        shutil.copytree(FACTORY.resolve().parents[1], plugin, ignore=shutil.ignore_patterns("__pycache__"))
        repository = root / "注文 アプリ"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(repository)], check=True)
        result = subprocess.run([sys.executable, "-B", str(plugin / "launcher/factory"), "domain", "show",
                                 "--repo", str(repository)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["nodes"], [])

    def test_too_long_proposal_asks_for_a_smaller_one(self):
        # Hidden characters are written as escapes, so the text grows on the screen.
        proposal = {"entries": [{"id": f"term-{n}", "label": f"語{n}", "context": "受注", "kind": "term",
                                 "text": "説明", "evidence": {"user_quote": f"{n} a" + "\u200b" * 1_300}}
                                for n in range(9)], "edges": []}
        digest = self.call("propose", proposal)["approval_digest"]
        before = self.knowledge_state()
        refused = self.call("apply", proposal, "--approve", digest, success=False, reply="code")
        self.assertEqual(refused["error"], "confirmation_too_long")
        self.assertIn("fewer entries", refused["message"])
        self.assertEqual(self.knowledge_state(), before)

    def test_apply_needs_a_person_and_can_be_resumed(self):
        proposal = {"entries": [{"id": "order", "label": "注文", "context": "受注",
                                 "kind": "term", "text": "購入依頼",
                                 "evidence": {"user_quote": "架空の発言"}}], "edges": []}
        digest = self.call("propose", proposal)["approval_digest"]
        before = self.knowledge_state()
        # The exact self-approval that used to succeed: no terminal, own digest.
        refused = self.call("apply", proposal, "--approve", digest, success=False)
        self.assertEqual(refused["error"], "human_confirmation_required")
        self.assertIn("interactive terminal", refused["message"])
        self.assertNotIn("架空の発言", json.dumps(refused, ensure_ascii=False))
        for reply in ("", "WRONG1", "y", digest):
            with self.subTest(reply=reply):
                refused = self.call("apply", proposal, "--approve", digest, success=False, reply=reply)
                self.assertEqual(refused["error"], "human_confirmation_required")
        self.assertEqual(self.knowledge_state(), before)
        # Refusal leaves nothing to clean up: the same proposal still applies.
        self.assertEqual(self.call("apply", proposal, "--approve", digest, reply="code")["status"], "applied")
        shown = self.shown.read_text(encoding="utf-8")
        for text in (digest, "claimed user statement", "架空の発言", "購入依頼", "add entry order"):
            self.assertIn(text, shown)
        saved = self.knowledge_state()
        # Repeating a saved proposal changes nothing, so it needs no person.
        again = self.call("propose", proposal)["approval_digest"]
        self.assertEqual(self.call("apply", proposal, "--approve", again)["status"], "unchanged")
        self.assertEqual(self.knowledge_state(), saved)
        self.assertEqual(self.call("show")["nodes"][0]["id"], "order")


if __name__ == "__main__":
    unittest.main()
