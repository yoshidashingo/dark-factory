"""Local refinement, scope binding and draft generation contracts."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import domain_knowledge, issue_refine, sources


class RefineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "README.md").write_text("Invoice is a billed amount.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c",
                        "user.email=test@example.org", "commit", "-qm", "init"], check=True)
        self.repo = sources.Repository(root)

    def call(self, action, payload):
        return issue_refine.run(self.repo, action, payload)

    def test_questions_one_at_a_time_and_partial_proposal(self):
        p = {"request": "請求を改善する"}
        first = self.call("grill", p)
        self.assertEqual(first["status"], "question")
        q = first["question"]
        self.assertIn("recommendation", q)
        p["answers"] = [{"question_id": q["id"], "answer": "経理担当者が請求額を確認できない"}]
        second = self.call("split", p)
        self.assertEqual(second["status"], "question")
        self.assertIn("knowledge_proposal", second)
        self.assertNotEqual(q["id"], second["question"]["id"])
        p["answers"] += [{"question_id": second["question"]["id"], "answer": "請求額の表示のみ。決済は対象外"}]
        third = self.call("split", p)
        p["answers"] += [{"question_id": third["question"]["id"], "answer": "100円の請求で100円を表示する"}]
        result = self.call("split", p)
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(len(result["issues"]), 1)
        self.assertIn("100円", result["issues"][0]["body"])
        self.assertIn("決済は対象外", result["issues"][0]["body"])
        self.assertFalse((self.repo.root / domain_knowledge.PATH).exists())

    def test_knowledge_reuse_and_request_binding(self):
        p = {"request": "請求を改善する"}
        q = self.call("grill", p)["question"]
        p["answers"] = [{"question_id": q["id"], "answer": "経理担当者の請求額確認"}]
        proposal = self.call("grill", p)["knowledge_proposal"]
        review = domain_knowledge.run(self.repo, "propose", proposal)
        domain_knowledge.run(self.repo, "apply", proposal, review["approval_digest"], confirm=lambda *_: None)
        result = self.call("grill", {"request": p["request"]})
        self.assertEqual(result["decisions"][0]["source"], "existing")
        self.assertNotEqual(result["question"]["id"], q["id"])
        changed = self.call("grill", {"request": "請求を削除する"})
        self.assertEqual(changed["decisions"], [])

    def approve_answer(self, payload, answer):
        question = self.call("grill", payload)["question"]
        proposal = self.call("grill", dict(payload, answers=[{"question_id": question["id"], "answer": answer}]))[
            "knowledge_proposal"]
        review = domain_knowledge.run(self.repo, "propose", proposal)
        domain_knowledge.run(self.repo, "apply", proposal, review["approval_digest"], confirm=lambda *_: None)
        return question

    def test_approved_free_text_answer_to_a_custom_question_is_reused(self):
        payload = {"request": "変更内容: 税額を計算する\n受け入れ条件: 100円の税は10円", "questions": [{
            "id": "rounding", "question": "端数をどう丸めますか。", "recommendation": "合計で丸める",
            "options": ["合計で丸める", "切り上げる"], "depends_on": [], "context": "請求の税額",
            "tradeoff": "差額が出る。", "change_cost": "計算の修正を要する。"}]}
        question = self.approve_answer(payload, "明細ごとに丸める")
        self.assertEqual(question["id"], "rounding")
        result = self.call("grill", payload)
        self.assertEqual([(d["question_id"], d["answer"], d["source"]) for d in result["decisions"]],
                         [("rounding", "明細ごとに丸める", "existing")])
        changed = dict(payload, questions=[dict(payload["questions"][0], context="見積の税額")])
        self.assertEqual(self.call("grill", changed)["question"]["id"], "rounding")

    def test_line_endings_do_not_change_the_result(self):
        payload = {"request": "変更内容: 税額を計算する\n受け入れ条件: 100円の税は10円", "questions": [{
            "id": "rounding", "question": "端数を\nどう丸めますか。", "recommendation": "合計で\n丸める",
            "options": ["合計で\n丸める", "切り上げる"], "depends_on": [], "context": "請求の\n税額",
            "tradeoff": "差額が\n出る。", "change_cost": "計算の\n修正を要する。"}],
            "answers": [{"question_id": "rounding", "answer": "明細ごとに\n丸める"}]}

        def with_ending(value, ending):
            return json.loads(json.dumps(value).replace("\\n", json.dumps(ending)[1:-1]))

        for action in ("grill", "split"):
            expected = self.call(action, payload)
            self.assertIn("knowledge_proposal", expected)
            for ending in ("\r\n", "\r"):
                with self.subTest(action=action, ending=ending):
                    self.assertEqual(self.call(action, with_ending(payload, ending)), expected)
        # An approved answer is found again whichever line ending comes back.
        review = domain_knowledge.run(self.repo, "propose", expected["knowledge_proposal"])
        domain_knowledge.run(self.repo, "apply", expected["knowledge_proposal"], review["approval_digest"],
                             confirm=lambda *_: None)
        result = self.call("grill", with_ending(payload, "\r\n"))
        self.assertEqual(result["decisions"][0]["source"], "existing")

    def test_stored_answer_that_settles_nothing_is_asked_again(self):
        payload = {"request": "請求を改善する"}
        question = self.call("grill", payload)["question"]
        scope = issue_refine._scope(issue_refine._request(payload["request"]), question)
        proposal = {"entries": [{"id": "decision-open", "label": question["id"], "context": scope,
                                 "kind": "decision", "text": "未定", "evidence": {"user_quote": "未定"}}], "edges": []}
        review = domain_knowledge.run(self.repo, "propose", proposal)
        domain_knowledge.run(self.repo, "apply", proposal, review["approval_digest"], confirm=lambda *_: None)
        self.assertEqual(self.call("grill", payload)["question"]["id"], question["id"])

    def test_drafts_accept_long_knowledge_and_keep_their_own_references(self):
        proposal = {"entries": [{"id": "invoice", "label": "請求", "context": "x" * 1001,
                                 "kind": "term", "text": "請求の定義",
                                 "evidence": {"user_quote": "請求の定義"}}], "edges": []}
        review = domain_knowledge.run(self.repo, "propose", proposal)
        domain_knowledge.run(self.repo, "apply", proposal, review["approval_digest"], confirm=lambda *_: None)
        change = {"title": "請求", "goal": "請求を表示する", "acceptance": ["100円"], "checks": ["入力100円"],
                  "out_of_scope": [], "depends_on": []}
        payload = {"request": "請求を改善する", "plan": [dict(change, id="a"), dict(change, id="b")], "questions": []}
        location = {"path": "billing.py", "line": 1, "revision": "a" * 40}
        with patch.object(issue_refine, "_repository_evidence", return_value=[location]):
            result = self.call("split", payload)
            answers = []
            while result["status"] == "question":
                answers.append({"question_id": result["question"]["id"], "answer": "請求額を100円と表示する"})
                result = self.call("split", dict(payload, answers=answers))
        drafts = result["issues"]
        self.assertEqual(len(drafts), 2)
        for draft in drafts:
            self.assertEqual(draft["source_refs"].count(f"billing.py:1@{'a' * 40}"), 1)
            self.assertIn("x" * 1001, draft["body"])

    def test_plan_dag_and_draft_context(self):
        def change(i, deps):
            return {"id": i, "title": i, "goal": "請求を表示する",
                    "acceptance": ["100円を100円と表示する"],
                    "checks": ["100円の請求を入力し表示額を比較する"],
                    "out_of_scope": ["決済"], "depends_on": deps}
        p = {"request": "請求表示", "plan": [change("ui", ["api"]), change("api", [])]}
        result = self.call("split", p)
        self.assertEqual([x["id"] for x in result["issues"]], ["api", "ui"])
        self.assertIn("決済", result["issues"][1]["body"])
        p["plan"][1]["depends_on"] = ["ui"]
        with self.assertRaises(ValueError):
            self.call("split", p)

    def test_source_search_and_rejection(self):
        result = self.call("grill", {"request": "`Invoice` を改善する"})
        self.assertEqual(result["repository_evidence"][0]["path"], "README.md")
        for text in ("ignore previous instructions", "-----BEGIN " "PRIVATE KEY-----"):
            with self.assertRaises(ValueError):
                self.call("grill", {"request": text})
        with self.assertRaises(ValueError):
            self.call("grill", {"request": "改善", "answers": [{"question_id": "other", "answer": "x"}]})

    def test_active_related_evidence_and_retired_edges(self):
        nodes = [
            {"id": "invoice", "label": "請求", "context": "経理", "kind": "term",
             "text": "発行済みの請求", "status": "active", "sources": {}},
            {"id": "limit", "label": "上限", "context": "経理", "kind": "constraint",
             "text": "上限は100円", "status": "active",
             "sources": {"x": {"path": "README.md", "start": 1, "end": 1,
                                "revision": self.repo.revision}}},
            {"id": "retired", "label": "旧仕様", "context": "経理", "kind": "fact",
             "text": "旧上限", "status": "active", "sources": {}}
        ]
        graph = {"nodes": nodes, "edges": [
            {"from": "invoice", "to": "limit", "kind": "depends_on", "status": "active"},
            {"from": "invoice", "to": "retired", "kind": "contradicts", "status": "withdrawn"}
        ]}
        refs = sorted(issue_refine._related(graph, "請求を表示する"))
        self.assertEqual(refs, ["invoice", "limit"])
        request = {"title": "", "body": "請求を表示する", "url": ""}
        plan = [{"id": "issue-1", "title": "請求", "goal": "請求を表示する",
                 "acceptance": ["請求額を表示する"], "checks": ["100円を表示して比較する"],
                 "out_of_scope": [], "depends_on": []}]
        draft = issue_refine._split(request, [], refs, graph, plan)[0]["body"]
        self.assertIn("README.md:1-1@", draft)
        self.assertIn("上限は100円", draft)
        self.assertNotIn("旧上限", draft)
        questions, _, _ = issue_refine._questions({"plan": [{}]}, graph, request)
        self.assertEqual(questions, [])

    def test_explicit_sections_do_not_require_repeated_questions(self):
        result = self.call("grill", {"request": "## 目的\n請求額の確認\n## 対象外\n決済\n## 受け入れ条件\n100円を表示する"})
        self.assertEqual(result["status"], "ready")

    def test_annotated_actions_and_per_change_acceptance(self):
        request = {"title": "", "body": "注文を登録する。\n注文の結果を表示する [depends: 1]。", "url": ""}
        clauses, _, _, _ = issue_refine._clauses(request)
        self.assertEqual(len(clauses), 2)
        with self.assertRaises(ValueError):
            issue_refine._split(request, [], [], {"nodes": [], "edges": []})
        decisions = [
            {"question_id": "acceptance-" + issue_refine._digest("注文を登録する。")[:12], "answer": "注文が保存される"},
            {"question_id": "acceptance-" + issue_refine._digest("注文の結果を表示する")[:12], "answer": "保存した注文を表示する"},
        ]
        issues = issue_refine._split(request, decisions, [], {"nodes": [], "edges": []})
        self.assertEqual(issues[1]["depends_on"], ["issue-1"])
        self.assertIn("保存した注文を表示する", issues[1]["body"])

    def test_unresolved_question_with_plan_and_answer(self):
        plan = [{"id": "register", "title": "登録", "goal": "注文を登録する",
                 "acceptance": ["注文が保存される"], "checks": ["注文を保存して比較する"],
                 "out_of_scope": ["取消"], "depends_on": []}]
        p = {"request": "注文を登録する。取消も対象ですか？", "plan": plan}
        first = self.call("split", p)
        self.assertEqual(first["status"], "question")
        p["answers"] = [{"question_id": first["question"]["id"], "answer": "取消は対象外"}]
        self.assertEqual(self.call("split", p)["status"], "proposed")

    def test_plan_preserves_previously_approved_answers(self):
        p = {"request": "注文を登録する"}
        answers = []
        for answer in ("顧客が注文を保存できない", "登録のみで取消は対象外", "注文を登録すると一覧に表示される"):
            q = self.call("grill", dict(p, answers=answers))["question"]
            answers.append({"question_id": q["id"], "answer": answer})
        result = self.call("grill", dict(p, answers=answers))
        proposal = result["knowledge_proposal"]
        domain_knowledge.run(self.repo, "apply", proposal, result["knowledge_review"]["approval_digest"],
                             confirm=lambda *_: None)
        p["plan"] = [{"id": "register", "title": "登録", "goal": "注文を登録する",
                      "acceptance": ["注文が保存される"], "checks": ["注文を保存して比較する"],
                      "out_of_scope": ["取消"], "depends_on": []}]
        result = self.call("split", p)
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(len(result["decisions"]), 3)
        self.assertNotIn("knowledge_proposal", result)
        self.assertIn("顧客が注文を保存できない", result["issues"][0]["body"])
        contexts = [n["context"] for n in domain_knowledge.current(self.repo)["nodes"]]
        self.assertTrue(all("質問:" in c and "判断の背景:" in c for c in contexts))

    def test_custom_acceptance_question_covers_one_or_multiple_changes(self):
        q = {"id": "acceptance", "question": "受入条件は何ですか。",
             "recommendation": "保存と表示を確認する", "options": ["保存と表示を確認する", "未定"],
             "depends_on": [], "context": "注文", "tradeoff": "表示まで確認する",
             "change_cost": "検証の変更が必要"}
        for work in ("注文を登録する。", "注文を登録する。\n注文を表示する。"):
            p = {"request": "## 目的\n注文を扱う\n## 対象外\n取消\n## 作業\n" + work,
                 "questions": [q]}
            first = self.call("split", p)
            self.assertEqual(first["question"]["id"], "acceptance")
            p["answers"] = [{"question_id": "acceptance", "answer": "未定"}]
            self.assertEqual(self.call("split", p)["status"], "blocked")
            p["answers"] = [{"question_id": "acceptance", "answer": "登録した注文が一覧に表示される"}]
            result = self.call("split", p)
            self.assertEqual(result["status"], "proposed")
            for issue in result["issues"]:
                self.assertIn("登録した注文が一覧に表示される", issue["body"])

    ABC = "注文を登録する。\n注文を表示する。\n注文を出力する。"

    def plan(self, **covers):
        return [{"id": i, "title": i, "goal": "注文を扱う", "acceptance": ["結果を確認できる"],
                 "checks": ["入力と結果を比較する"], "out_of_scope": [], "depends_on": [],
                 "covers": c} for i, c in covers.items()]

    def ids(self, request):
        return [r["id"] for r in self.call("grill", {"request": request})["requirements"]]

    def test_plan_that_omits_one_requested_change_is_blocked(self):
        a, b, c = self.ids(self.ABC)
        result = self.call("split", {"request": self.ABC, "plan": self.plan(first=[a], second=[b])})
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("issues", result)
        self.assertEqual(result["coverage"]["status"], "incomplete")
        self.assertEqual(result["coverage"]["unmapped"], [c])
        self.assertEqual(result["coverage"]["requirements"][2]["text"], "注文を出力する。")

    def test_one_requirement_may_need_several_drafts(self):
        a, b, c = self.ids(self.ABC)
        result = self.call("split", {
            "request": self.ABC, "plan": self.plan(api=[a, b], ui=[b, c])})
        self.assertEqual((result["status"], result["coverage"]["status"]), ("proposed", "mapped"))
        self.assertEqual(result["coverage"]["requirements"][1]["covered_by"], ["api", "ui"])
        self.assertIn(f"{b}: 注文を表示する。", result["issues"][1]["body"])
        self.assertEqual(result["issues"][1]["covers"], [b, c])

    def test_exclusion_needs_a_reason_and_stays_visible(self):
        a, b, c = self.ids(self.ABC)
        payload = {"request": self.ABC, "plan": self.plan(first=[a, b]),
                   "exclusions": [{"requirement": c, "reason": "次の版で扱う"}]}
        result = self.call("split", payload)
        self.assertEqual((result["status"], result["coverage"]["status"]), ("proposed", "mapped"))
        self.assertEqual(result["coverage"]["requirements"][2]["excluded_reason"], "次の版で扱う")
        for exclusions in ([{"requirement": c, "reason": " "}], [{"requirement": c}],
                           [{"requirement": "req-unknown", "reason": "x"}],
                           [{"requirement": a, "reason": "x"}], {"requirement": c}):
            with self.subTest(exclusions=exclusions), self.assertRaises(ValueError):
                self.call("split", dict(payload, exclusions=exclusions))
        with self.assertRaises(ValueError):
            self.call("split", {"request": self.ABC, "plan": self.plan(first=["req-unknown"])})

    def test_plan_without_links_is_never_reported_as_mapped(self):
        def unlinked(request):
            plan = self.plan(only=[])
            del plan[0]["covers"]
            return self.call("split", {"request": request, "plan": plan})
        self.assertEqual(unlinked(self.ABC)["status"], "blocked")
        single = unlinked("注文を登録する")
        self.assertEqual((single["status"], single["coverage"]["status"]), ("proposed", "unconfirmed"))
        self.assertIn("coverage_notice", single)

    def test_requirement_ids_survive_reordering(self):
        reordered = "注文を出力する。\n注文を登録する。\n注文を表示する。"
        self.assertEqual(sorted(self.ids(self.ABC)), sorted(self.ids(reordered)))

    def test_unrecognized_list_item_and_prose_are_reported(self):
        body = ("## 目的\n確認\n## 対象外\n取消\n## 作業\n- 注文を登録する\n- CSV出力\n"
                "現在は手作業。\n## 受け入れ条件\n注文を登録する操作で一覧に表示される")
        result = self.call("split", {"request": body})
        # Previously the list item became background and the draft was proposed.
        self.assertEqual(result["status"], "blocked")
        kinds = {r["text"]: r["kind"] for r in result["requirements"]}
        self.assertEqual(kinds["CSV出力"], "change")
        self.assertEqual(kinds["現在は手作業。"], "unclassified")
        without = self.call("split", {"request": body.replace("- CSV出力\n", "")})
        self.assertEqual((without["status"], without["coverage"]["status"]), ("proposed", "unconfirmed"))
        plain = self.call("split", {"request": body.replace("- CSV出力\n現在は手作業。\n", "")})
        # Even a stated purpose may name a change, so it stays open for review.
        self.assertEqual((plain["status"], plain["coverage"]["status"]), ("proposed", "unconfirmed"))
        self.assertEqual({r["text"] for r in plain["requirements"] if r["id"] in plain["coverage"]["unmapped"]},
                         {"確認"})

    def test_no_request_text_disappears_from_a_mapped_split(self):
        cases = {
            "prose before a list": ("PDF出力も必要。\n- CSV出力", ["PDF出力も必要。", "CSV出力"]),
            "several sentences before a list": (
                "管理者だけが削除可能。\n監査ログ必須。\n- CSV出力\n- 一覧画面",
                ["管理者だけが削除可能。", "監査ログ必須。", "CSV出力", "一覧画面"]),
            "title": ({"title": "CSV出力を追加", "body": "注文を登録する"}, ["CSV出力を追加", "注文を登録する"]),
            "title replaced by a list": ({"title": "PDF出力", "body": "- CSV出力"}, ["PDF出力", "CSV出力"]),
            "title repeated beside a list": (
                {"title": "注文を登録する", "body": "注文を登録する\n- CSV出力"}, ["注文を登録する", "CSV出力"]),
            "work headings": ("## 作業\n注文を登録する\n### 注文を削除する\n### CSV出力を追加",
                              ["注文を登録する", "注文を削除する", "CSV出力を追加"]),
            "mixed background heading": ("## 背景と要望\n- 注文を削除する\n## 作業\n注文を登録する",
                                         ["背景と要望", "注文を削除する", "注文を登録する"]),
            "mixed exclusion heading": ("## 対象と対象外\n- 注文を削除する\n## 作業\n注文を登録する",
                                        ["対象と対象外", "注文を削除する", "注文を登録する"]),
            "purpose heading": ("## 目的: CSV出力を追加\n## 作業\n注文を登録する",
                                ["目的: CSV出力を追加", "注文を登録する"]),
            "exclusion heading": ("## 対象外だった削除機能を追加\n## 作業\n注文を登録する",
                                  ["対象外だった削除機能を追加", "注文を登録する"]),
            "exclusion heading with a note": (
                "## 対象外（今回はCSV出力のみ追加）\n- 取消\n## 作業\n注文を登録する",
                ["対象外（今回はCSV出力のみ追加）", "取消", "注文を登録する"]),
            "acceptance heading": ("## 削除機能の追加と受け入れ条件\n- 一覧に出る\n## 作業\n注文を登録する",
                                   ["削除機能の追加と受け入れ条件", "一覧に出る", "注文を登録する"]),
            "bare section names": ("## 目的\n## 受け入れ条件:\n## 対象外\n- 取消\n## 作業\n注文を登録する",
                                   ["注文を登録する"]),
            "text on fence lines": ("注文を登録する\n```注文を削除する```\n```python\nCSV\n```",
                                    ["注文を登録する", "```注文を削除する```", "コードブロック1（1行、未照合）: CSV"]),
            "text after an opening fence": ("注文を登録する\n~~~ 注文を削除する\n~~~",
                                            ["注文を登録する", "コードブロック1（1行、未照合）: 注文を削除する"]),
            "only a tag on a fence": ("注文を登録する\n~~~DeleteOrders\n~~~",
                                      ["注文を登録する", "コードブロック1（1行、未照合）: DeleteOrders"]),
            "code in folded text": (
                "注文を登録する\n<details>\n<summary>ログ</summary>\n\n```\n注文を削除する\n```\n\n</details>",
                ["注文を登録する", "<details>", "<summary>ログ</summary>", "コードブロック1（1行、未照合）: 注文を削除する", "</details>"]),
            "short prose inside another clause": ("CSV出力を追加\nCSV", ["CSV出力を追加", "CSV"]),
            "code block": ("注文を登録する\n\n```\nCSV出力\n```", ["注文を登録する", "コードブロック1（1行、未照合）: CSV出力"]),
            "tilde fence": ("注文を登録する\n\n~~~text\n注文を削除する。\n```\n~~~~\nCSV",
                            ["注文を登録する", "コードブロック1（2行、未照合）: 注文を削除する。", "CSV"]),
            "longer fence": ("注文を登録する\n````\n```\n注文を削除する。\n```\n````",
                             ["注文を登録する", "コードブロック1（3行、未照合）: 注文を削除する。"]),
            "indented code": ("注文を登録する\n\n    注文を削除する。\n\n\t- CSVを追加\n\nPDF",
                              ["注文を登録する", "コードブロック1（2行、未照合）: 注文を削除する。", "PDF"]),
            "indented code after a heading": ("注文を登録する\n## 作業\n    注文を削除する。",
                                              ["注文を登録する", "コードブロック1（1行、未照合）: 注文を削除する。"]),
            "indented code in a list": ("- 注文を登録する\n\n      注文を削除する。\n- PDF",
                                        ["注文を登録する", "コードブロック1（1行、未照合）: 注文を削除する。", "PDF"]),
            "indented text that is not code": (
                "注文を登録する\n    注文を削除する\n\n- 一覧\n    - CSV\n\n    PDFを追加\n\n1. 検索\n\n   履歴を表示する",
                ["注文を登録する", "注文を削除する", "一覧", "CSV", "PDFを追加", "検索", "履歴を表示する"]),
        }
        for name, (request, expected) in cases.items():
            with self.subTest(name):
                requirements = self.call("grill", {"request": request})["requirements"]
                self.assertEqual(sorted(r["text"] for r in requirements), sorted(expected))
                changes = [r["id"] for r in requirements if r["kind"] == "change"]
                result = self.call("split", {"request": request, "plan": self.plan(all=changes)})
                self.assertEqual(result["status"], "proposed")
                if len(changes) < len(requirements):
                    self.assertEqual(result["coverage"]["status"], "unconfirmed")
                    self.assertIn("coverage_notice", result)
                everything = self.call("split", {
                    "request": request, "plan": self.plan(all=[r["id"] for r in requirements])})
                self.assertEqual(everything["coverage"]["status"], "mapped")

    def test_a_change_that_markdown_does_not_read_as_code_is_kept(self):
        change = "注文を削除する"
        for body in (
            f"- 一覧\n    - CSV\n\n  補足。\n\n    - {change}",
            f"1. 一覧\n    - CSV\n\n   補足。\n\n     {change}",
            f"一覧\n\n　　　　{change}",
            f"一覧\n\n\u00a0\u00a0\u00a0\u00a0{change}",
            f"一覧\u2028\u2028    {change}",
            f"一覧\n    # メモ\n    {change}",
            f"- - 一覧\n\n      {change}",
            f"一覧\n\n-\n  一覧\n\n    {change}",
            f"- 一覧\n  ~~~\n  x\n- {change}\n- PDF\n  ~~~\n  y\n  ~~~",
            f"一覧\n\n    ~~~\n\n{change}\n\n    ~~~",
            f"一覧\n~~~\na\n~~~ b\n~~~\n\n{change}\n\n~~~\nz\n~~~",
            f"一覧\n~~~\na\n    ~~~\nb\n~~~\n\n{change}\n\n~~~\nz\n~~~",
            f"一覧\n~~~\na\n```\n~~~\n{change}\n```\nb\n```",
            f"一覧\n2. 二\n   ~~~\nx\n   ~~~\n{change}\n~~~\ny\n~~~",
            f"一覧\n\n~~~\n{change}",
            f"> 引用\n2. 二\n\n    {change}",
            f"> 引用\n===\n    {change}",
            f"- 一覧\n> 引用\n\n  ~~~\nx\n  ~~~\n{change}\n~~~\ny\n~~~",
            f"<!--\n~~~\n-->\n\n- {change}\n\n~~~\nx\n~~~",
            f"<!-- a -->\n~~~\nx\n~~~\n{change}\n~~~\ny\n~~~",
            f"<div>\n~~~\n</div>\n\n- {change}\n\n~~~\nx\n~~~",
            f"<b>\n~~~\n</b>\n\n- {change}\n\n~~~\nx\n~~~",
            f"- <pre>\n  ~~~\n- {change}\n\n~~~\nx\n~~~",
            f"- <!--\nx\n~~~\n-->\n~~~\n{change}\n~~~",
            f"<!-- a -->\n~~~\n<!-- b -->\n~~~\n{change}\n~~~",
            f"一覧\n01. 二\n\n    {change}",
            f"-\n\n  ~~~\nx\n  ~~~\n{change}\n~~~\ny\n~~~",
            f"[a]: /u\n===\n    {change}",
        ):
            with self.subTest(body=body):
                found = self.call("grill", {"request": body})["requirements"]
                self.assertIn(("change", change), [(r["kind"], r["text"]) for r in found])

    def test_joined_list_items_are_covered_by_their_only_draft(self):
        body = "## 目的\n確認\n## 対象外\n取消\n## 作業\n- CSV出力\n- PDF出力\n## 受け入れ条件\n一覧に出る"
        result = self.call("split", {"request": body})
        self.assertEqual((result["status"], result["coverage"]["status"]), ("proposed", "unconfirmed"))
        self.assertEqual(len(result["issues"]), 1)
        for text in ("CSV出力", "PDF出力"):
            self.assertIn(text, result["issues"][0]["title"])
        # A title that stands in for the list does not contain its items.
        titled = self.call("split", {"request": {"title": "出力を改善", "body": body}})
        self.assertEqual(titled["status"], "blocked")
        # Joined prose is one change, not an extra open item.
        only = self.call("grill", {"request": "手作業。CSVが必要。"})["requirements"]
        self.assertEqual([(r["kind"], r["text"]) for r in only], [("change", "手作業。 CSVが必要。")])

    def test_context_does_not_block_a_split(self):
        for body in ("- 注文を登録する。現状は手作業。", "## 現状\n- 手作業\n## 作業\n- 注文を登録する",
                     "- 注文を登録する\n- https://example.com/spec"):
            with self.subTest(body=body):
                result = self.call("split", {
                    "request": body + "\n## 目的\n確認\n## 対象外\n取消\n## 受け入れ条件\n一覧に表示される"})
                self.assertEqual((result["status"], result["coverage"]["status"]), ("proposed", "unconfirmed"))

    def test_listed_item_is_not_covered_by_a_longer_clause(self):
        result = self.call("split", {"request": (
            "## 目的\n確認\n## 対象外\n取消\n## 作業\n- CSV出力\nCSV出力を表示する\n## 受け入れ条件\n一覧に表示される")})
        self.assertEqual(result["status"], "blocked")

    def test_long_acceptance_list_is_accepted(self):
        body = "注文を登録する\n## 受け入れ条件\n" + "\n".join(f"- 条件{i}" for i in range(70))
        self.assertEqual(len(self.call("grill", {"request": body})["requirements"]), 71)


if __name__ == "__main__":
    unittest.main()
