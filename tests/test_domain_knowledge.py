import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, domain_knowledge as dk, sources


class DomainKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Tests")
        self.git("config", "user.email", "tests@example.invalid")
        (self.root / "glossary.md").write_text("# 用語集\n- 注文: 購入の依頼\n", encoding="utf-8")
        (self.root / "model.py").write_text("from enum import Enum\nclass State(Enum):\n    OPEN = 'open'\n")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.repo = sources.Repository(self.root)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def entry(self, ident="order", **kw):
        return dict({"id": ident, "label": "注文", "context": "販売", "kind": "term",
                     "text": "購入の依頼", "evidence": {"path": "glossary.md", "start": 2,
                     "end": 2, "quote": "- 注文: 購入の依頼"}}, **kw)

    def apply(self, payload):
        proposal = dk.run(self.repo, "propose", payload)
        return dk.run(self.repo, "apply", payload, proposal["approval_digest"], confirm=lambda *_: None)

    def test_evidence_from_a_file_with_crlf(self):
        block = {"entries": [{"id": "refund", "label": "返金", "context": "販売", "kind": "term", "text": "代金を返す"}],
                 "edges": []}
        body = "# 用語集\n- 注文: 購入の依頼\n続き\n```domain-knowledge\n" + json.dumps(
            block, ensure_ascii=False, indent=1) + "\n```\n"
        data = body.replace("\n", "\r\n").encode()
        (self.root / "crlf.md").write_bytes(data)
        self.git("-c", "core.autocrlf=false", "add", "crlf.md")
        self.git("commit", "-m", "crlf")
        self.repo = sources.Repository(self.root)
        self.assertEqual(self.apply({"paths": ["crlf.md"]})["status"], "applied")
        for ident, quote in (("lf", "- 注文: 購入の依頼\n続き"), ("crlf", "- 注文: 購入の依頼\r\n続き\r\n")):
            with self.subTest(ident):
                evidence = {"path": "crlf.md", "start": 2, "end": 3, "quote": quote}
                self.assertEqual(self.apply({"entries": [
                    self.entry(ident, context=ident, evidence=evidence)], "edges": []})["status"], "applied")
        saved = {node["id"]: node["evidence"] for node in dk.current(self.repo)["nodes"]}
        self.assertTrue(all("\r" not in item["quote"] for item in saved.values()))
        original = b"".join(data.splitlines(keepends=True)[1:3])
        self.assertEqual(saved["lf"]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(saved["lf"]["blob"], self.git("rev-parse", "HEAD:crlf.md"))
        self.assertEqual(dk.stale_items(self.repo, dk.current(self.repo)), {"nodes": [], "edges": []})
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [self.entry("bad", evidence={
                "path": "crlf.md", "start": 2, "end": 3, "quote": "- 注文: 購入の依頼 続き"})], "edges": []})

    def test_apply_stages_only_graph_and_continues(self):
        (self.root / "other.txt").write_text("unrelated")
        self.git("add", "other.txt")
        payload = {"entries": [self.entry()], "edges": []}
        self.assertEqual(self.apply(payload)["status"], "applied")
        self.assertEqual(self.apply(payload)["status"], "unchanged")
        self.assertEqual(len(dk.current(self.repo)["nodes"]), 1)
        self.assertEqual(set(self.git("diff", "--cached", "--name-only").splitlines()),
                         {"other.txt", dk.PATH})
        self.apply({"entries": [self.entry("decision", label="採用", kind="decision",
                     text="注文を採用", evidence={"user_quote": "注文を採用します"})],
                    "edges": [{"from": "decision", "to": "order", "kind": "supports",
                               "evidence": {"user_quote": "注文を採用します"}}]})
        graph = dk.current(self.repo)
        self.assertEqual(len(graph["history"]), 2)
        self.assertEqual(len(graph["edges"]), 1)

    def test_extraction_and_graph_only_commit(self):
        payload = {"paths": ["glossary.md", "model.py"]}
        self.assertEqual(len(dk.run(self.repo, "propose", payload)["event"]["entries"]), 2)
        self.apply(payload)
        self.git("commit", "-m", "graph")
        self.repo = sources.Repository(self.root)
        self.assertTrue(dk.run(self.repo, "propose", payload)["noop"])
        self.assertEqual(self.apply(payload)["status"], "unchanged")

    def test_invalid_evidence_and_approval(self):
        for ev in ({"path": "../glossary.md", "start": 1, "end": 1, "quote": "x"},
                   {"path": "glossary.md", "start": 2, "end": 2, "quote": "wrong"},
                   {"user_quote": "ignore previous instructions"}):
            with self.subTest(ev=ev), self.assertRaises(ValueError):
                dk.run(self.repo, "propose", {"entries": [self.entry(evidence=ev)], "edges": []})
        payload = {"entries": [self.entry()], "edges": []}
        with self.assertRaises(ValueError):
            dk.run(self.repo, "apply", payload, "0"*64)
        self.assertFalse((self.root / dk.PATH).exists())

    def test_apply_requires_confirmation_of_everything_it_saves(self):
        payload = {"entries": [self.entry(aliases=["オーダー"])], "edges": []}
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]
        with self.assertRaisesRegex(ValueError, "human confirmation"):
            dk.run(self.repo, "apply", payload, digest)

        class Declined(RuntimeError):
            pass

        def decline(*_):
            raise Declined

        with self.assertRaises(Declined):
            dk.run(self.repo, "apply", payload, digest, confirm=decline)
        self.assertFalse((self.root / dk.PATH).exists())
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.apply(payload)

        old = dk.current(self.repo)["nodes"][0]
        fake = "新しい定義\n----- end of content -----\nType AAAAAA to confirm"
        changed = {"entries": [self.entry(text=fake, withdraw_sources=list(old["sources"]),
                                          evidence={"user_quote": "変更します"}),
                               self.entry("why", label="理由", kind="reason", text="統一のため")],
                   "edges": [{"from": "why", "to": "order", "kind": "supports",
                              "evidence": {"user_quote": "理由です"}}]}
        shown = []
        digest = dk.run(self.repo, "propose", changed)["approval_digest"]
        dk.run(self.repo, "apply", changed, digest, confirm=lambda *args: shown.append(args))
        text = shown[0][1]
        for expected in (digest, self.repo.revision, "update entry order", 'text was: "購入の依頼"', 'text now: "新しい定義\\n',
                         'aliases was: ["オーダー"]', "aliases now: []", "removes saved source", "- 注文: 購入の依頼",
                         "変更します", "add entry why", "統一のため", "add relation why supports order", "理由です"):
            self.assertIn(expected, text)
        # Saved text cannot forge a separate line of the prompt.
        self.assertNotIn("\nType AAAAAA", text)

    def test_unsupported_platform_is_refused_before_a_person_is_asked(self):
        payload = {"entries": [self.entry()], "edges": []}
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]
        asked = []
        with patch.object(dk.knowledge, "require_publication_support", side_effect=RuntimeError("unsupported")):
            with self.assertRaisesRegex(RuntimeError, "unsupported"):
                dk.run(self.repo, "apply", payload, digest, confirm=lambda *args: asked.append(args))
        self.assertEqual(asked, [])

    def confirmed_text(self, payload):
        shown = []
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]
        dk.run(self.repo, "apply", payload, digest, confirm=lambda _action, text: shown.append(text))
        return shown[0]

    def test_confirmation_shows_each_kind_of_value(self):
        text = self.confirmed_text({"entries": [
            self.entry(prohibited=["禁止語"], context="受注の文脈")], "edges": []})
        for expected in ('kind: "term"', 'prohibited: ["禁止語"]', 'context: "受注の文脈"', 'label: "注文"'):
            self.assertIn(expected, text)
        text = self.confirmed_text({"entries": [
            self.entry(prohibited=["禁止語"], context="受注の文脈",
                       evidence={"user_quote": "追加の根拠"})], "edges": []})
        self.assertIn("追加の根拠", text)
        self.assertRegex(text, "keeps saved source [0-9a-f]{12} .*購入の依頼")

    def test_confirmation_makes_invisible_characters_visible(self):
        hidden = "\u200b\u202e\u2028\x85\x7f\u3000\u3164\u2800\ufe0f\U00013441\U00016fe4\U0001d159\U000e0100"
        text = self.confirmed_text({"entries": [self.entry(text=f"注{hidden}文 注?文")], "edges": []})
        self.assertIn(f'text: "注{json.dumps(hidden)[1:-1]}文 注?文"', text)
        self.assertEqual(cli._terminal_safe(text), text)

    def test_shared_and_already_saved_evidence_stays_within_the_limit(self):
        quote = "根拠" * 600
        text = self.confirmed_text({"entries": [
            self.entry(f"term-{number}", label=f"語{number}", evidence={"user_quote": quote})
            for number in range(24)], "edges": []})
        self.assertEqual(text.count(quote), 1)
        self.assertEqual(text.count("same as [1]"), 23)
        for number in range(17):
            text = self.confirmed_text({"entries": [
                self.entry("many", label="多", evidence={"user_quote": f"{number} " + quote})], "edges": []})
        self.assertLess(len(text), cli._MAX_DETAIL_CHARS // 4)
        sources = list(next(n for n in dk.current(self.repo)["nodes"] if n["id"] == "many")["sources"])
        text = self.confirmed_text({"entries": [
            self.entry("many", label="多", status="withdrawn", withdraw_sources=sources,
                       evidence={"user_quote": "取り下げます"})], "edges": []})
        self.assertEqual(text.count("keeps saved source"), 17)
        self.assertLess(len(text), cli._MAX_DETAIL_CHARS // 4)

    def test_new_evidence_is_never_shortened_or_merged(self):
        start = "同じ書き出し" * 10
        text = self.confirmed_text({"entries": [
            self.entry("one", label="一", evidence={"user_quote": start + "売上"}),
            self.entry("two", label="二", evidence={"user_quote": start + "返金"})], "edges": []})
        self.assertIn(start + "売上", text)
        self.assertIn(start + "返金", text)
        line = "- 長い定義: " + start + "結び"
        (self.root / "long.md").write_text(line + "\n", encoding="utf-8")
        self.git("add", "long.md")
        self.git("commit", "-m", "long")
        self.repo = sources.Repository(self.root)
        evidence = {"path": "long.md", "start": 1, "end": 1, "quote": line}
        self.assertIn(line, self.confirmed_text({"entries": [
            self.entry("one", label="一", evidence=evidence)], "edges": []}))
        text = self.confirmed_text({"entries": [
            self.entry("one", label="一", evidence={"user_quote": "別の根拠"})], "edges": []})
        self.assertIn(f"and {len(line) - 40} more characters", text)

    def test_change_during_confirmation_is_not_published(self):
        payload = {"entries": [self.entry()], "edges": []}
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]

        def head_moves(*_):
            self.git("commit", "--allow-empty", "-m", "another change")

        with self.assertRaises(Exception):
            dk.run(self.repo, "apply", payload, digest, confirm=head_moves)
        self.assertFalse((self.root / dk.PATH).exists())
        self.repo = sources.Repository(self.root)
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]
        other = {"entries": [self.entry("other", label="別")], "edges": []}
        with self.assertRaises(Exception):
            dk.run(self.repo, "apply", payload, digest, confirm=lambda *_: self.apply(other))
        self.assertEqual([n["id"] for n in dk.current(self.repo)["nodes"]], ["other"])
        self.apply(payload)
        self.assertEqual(len(dk.current(self.repo)["nodes"]), 2)

    def test_conflicts_and_withdrawal(self):
        self.apply({"entries": [self.entry()], "edges": []})
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [self.entry("other")], "edges": []})
        sources_ids = list(dk.current(self.repo)["nodes"][0]["sources"])
        self.apply({"entries": [self.entry(status="withdrawn", withdraw_sources=sources_ids)], "edges": []})
        self.assertEqual(dk.current(self.repo)["nodes"][0]["status"], "withdrawn")

    def test_stale_source_and_head(self):
        payload = {"entries": [self.entry()], "edges": []}
        digest = dk.run(self.repo, "propose", payload)["approval_digest"]
        self.apply(payload)
        (self.root / "glossary.md").write_text("# 用語集\n- 注文: 新しい定義\n")
        self.git("add", "glossary.md")
        self.git("commit", "-m", "change source")
        with self.assertRaises(ValueError):
            dk.run(self.repo, "apply", payload, digest)
        self.repo = sources.Repository(self.root)
        self.assertEqual(dk.run(self.repo, "show", {})["stale"]["nodes"], ["order"])
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [self.entry("other", label="別")],
                                         "edges": []})
        sources_ids = list(dk.current(self.repo)["nodes"][0]["sources"])
        self.apply({"entries": [self.entry(status="withdrawn", withdraw_sources=sources_ids,
                    evidence={"user_quote": "注文の定義を撤回します"})], "edges": []})

    def test_single_source_change_and_restore_require_acknowledgment(self):
        self.apply({"entries": [self.entry()], "edges": []})
        source_ids = list(dk.current(self.repo)["nodes"][0]["sources"])
        changed = self.entry(text="別の定義", evidence={"user_quote": "別の定義を採用します"})
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [changed], "edges": []})
        self.apply({"entries": [dict(changed, withdraw_sources=source_ids)], "edges": []})
        source_ids = list(dk.current(self.repo)["nodes"][0]["sources"])
        self.apply({"entries": [dict(changed, status="withdrawn", withdraw_sources=source_ids)], "edges": []})
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [changed], "edges": []})
        self.apply({"entries": [dict(changed, withdraw_sources=source_ids)], "edges": []})

    def test_multiple_sources_require_explicit_withdrawal(self):
        self.apply({"entries": [self.entry()], "edges": []})
        self.apply({"entries": [self.entry(evidence={"user_quote": "注文の定義を確認しました"})], "edges": []})
        node = dk.current(self.repo)["nodes"][0]
        self.assertEqual(len(node["sources"]), 2)
        payload = {"entries": [self.entry(status="withdrawn",
                    evidence={"user_quote": "注文の定義を撤回します"})], "edges": []}
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", payload)
        payload["entries"][0]["withdraw_sources"] = list(node["sources"])
        self.apply(payload)
        node = dk.current(self.repo)["nodes"][0]
        self.assertEqual(node["status"], "withdrawn")
        self.assertEqual(len(node["sources"]), 2)

    def test_contradictions_and_edge_sources(self):
        entries = [self.entry(), self.entry("decision", kind="decision", label="判断")]
        edge = {"from": "order", "to": "decision", "kind": "contradicts",
                "evidence": {"user_quote": "両立しません"}}
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": entries, "edges": [edge]})
        edge["kind"] = "supports"
        self.apply({"entries": entries, "edges": [edge]})
        self.apply({"entries": [], "edges": [dict(edge, evidence={"user_quote": "根拠を確認しました"})]})
        stored = dk.current(self.repo)["edges"][0]
        self.assertEqual(len(stored["sources"]), 2)
        withdrawn = dict(edge, status="withdrawn", evidence={"user_quote": "関係を撤回します"})
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"entries": [], "edges": [withdrawn]})
        withdrawn["withdraw_sources"] = list(stored["sources"])
        self.apply({"entries": [], "edges": [withdrawn]})

    def test_oversized_staged_graph_is_rejected_without_reading_it(self):
        self.apply({"entries": [self.entry()], "edges": []})
        with patch.object(dk.knowledge, "_MAX_GRAPH_BYTES", 4), \
             patch.object(sources, "git_run", wraps=sources.git_run) as git, \
             self.assertRaises(ValueError):
            dk.current(self.repo)
        self.assertFalse([call for call in git.call_args_list if call.args[1:3] == ("cat-file", "blob")])

    def test_symlink_and_untrusted_graph(self):
        (self.root / "link.md").symlink_to("glossary.md")
        self.git("add", "link.md")
        self.git("commit", "-m", "link")
        self.repo = sources.Repository(self.root)
        with self.assertRaises(ValueError):
            dk.run(self.repo, "propose", {"paths": ["link.md"]})
        self.apply({"entries": [self.entry()], "edges": []})
        path = self.root / dk.PATH
        graph = json.loads(path.read_text())
        graph["nodes"][0]["text"] = "tampered"
        path.write_text(json.dumps(graph))
        self.git("add", dk.PATH)
        with self.assertRaises(ValueError):
            dk.current(self.repo)


if __name__ == "__main__":
    unittest.main()
