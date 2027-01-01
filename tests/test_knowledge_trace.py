"""Tracing approved domain knowledge to code and back, on small local repositories."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from factory import domain_knowledge, knowledge_trace, sources
from factory.sources import Repository

FACTORY = Path(__file__).resolve().parents[1] / "plugins/factory/launcher/factory"
ORDERS = "def confirm(order):\n    order.state = 'fixed'\n    return order\n"
BILLING = "def confirm(bill):\n    bill.closed = True\n    return bill\n"
API = "from orders import confirm\n\n\ndef post_order(order):\n    return confirm(order)\n"


class TraceFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.name", "Factory Tests")
        self.git("config", "user.email", "factory-tests@example.invalid")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files, message="change"):
        for name, text in files.items():
            if text is None:
                self.git("rm", "-q", name)
                continue
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
            self.git("add", name)
        self.git("commit", "-qm", message)

    def approve(self, entries, edges=(), commit=True):
        repo = Repository(self.root)
        proposal = {"entries": entries, "edges": list(edges)}
        digest = domain_knowledge.run(repo, "propose", proposal)["approval_digest"]
        domain_knowledge.run(repo, "apply", proposal, digest, confirm=lambda *_args: None)
        if commit:
            self.git("commit", "-qm", "knowledge")

    def lines(self, path, start, end):
        text = (self.root / path).read_text(encoding="utf-8").splitlines()
        return {"path": path, "start": start, "end": end, "quote": "\n".join(text[start - 1:end])}

    @staticmethod
    def entry(ident, label, context, evidence, kind="term", text="確認した内容"):
        return {"id": ident, "label": label, "context": context, "kind": kind,
                "text": text, "evidence": evidence}

    def trace(self, **query):
        return knowledge_trace.run(Repository(self.root), query)

    @staticmethod
    def pick(result, **want):
        return [r for r in result["relations"] if all(r[k] == v for k, v in want.items())]


class KnowledgeTraceTests(TraceFixture):
    def shop(self):
        """Orders and billing share a term and a function name."""
        self.commit({"orders.py": ORDERS, "billing.py": BILLING, "api.py": API,
                     "glossary.md": "受注の確定は出荷を許可する。\n請求の確定は締め処理である。\n"})
        self.approve([
            self.entry("order-confirm", "確定", "受注", self.lines("glossary.md", 1, 1)),
            self.entry("bill-confirm", "確定", "請求", self.lines("glossary.md", 2, 2)),
            self.entry("order-rule", "受注確定規則", "受注", self.lines("orders.py", 2, 2), "rule"),
            self.entry("bill-rule", "請求確定規則", "請求", self.lines("billing.py", 2, 2), "rule"),
        ], [
            {"from": "order-rule", "to": "order-confirm", "kind": "depends_on",
             "evidence": self.lines("orders.py", 2, 2)},
            {"from": "bill-rule", "to": "bill-confirm", "kind": "depends_on",
             "evidence": self.lines("billing.py", 2, 2)},
        ])

    def test_term_and_changed_file_reach_the_same_relations_without_mixing_areas(self):
        self.shop()
        self.assertEqual(self.trace(label="確定")["status"], "ambiguous")
        self.assertEqual({m["context"] for m in self.trace(label="確定")["matches"]}, {"受注", "請求"})
        forward = self.trace(label="確定", context="受注")
        self.assertEqual(forward["status"], "found")
        self.assertEqual({r["knowledge"] for r in forward["relations"]}, {"order-confirm", "order-rule"})
        self.assertNotIn("billing.py", {(r["location"] or {}).get("path") for r in forward["relations"]})
        # The document that explains the term, the code and its caller are three kinds of relation.
        quote, = self.pick(forward, knowledge="order-confirm", relation="quoted_from")
        self.assertEqual((quote["location"]["path"], quote["state"]), ("glossary.md", "confirmed"))
        self.assertFalse(self.pick(forward, knowledge="order-confirm", relation="evidence_in_definition"))
        code, = self.pick(forward, relation="evidence_in_definition")
        self.assertEqual((code["knowledge"], code["location"]["path"], code["symbol"], code["state"]),
                         ("order-rule", "orders.py", "confirm", "confirmed"))
        caller, = self.pick(forward, relation="referenced_by")
        self.assertEqual((caller["location"]["path"], caller["symbol"], caller["state"], caller["via"]),
                         ("api.py", "post_order", "inferred", code["id"]))
        for query in ({"paths": ["orders.py"]}, {"symbol": "confirm", "path": "orders.py"}):
            backward = self.trace(**query)
            self.assertEqual({r["knowledge"] for r in backward["relations"]}, {"order-rule"})
            self.assertEqual(self.pick(backward, relation="evidence_in_definition"), [code])
            self.assertEqual(self.pick(backward, relation="related_knowledge"),
                             self.pick(forward, relation="related_knowledge"))
        # A changed caller leads back over the whole path to the approved evidence.
        from_caller = self.trace(paths=["api.py"])
        self.assertIn(caller, from_caller["relations"])
        self.assertIn(code, from_caller["relations"])

    def test_names_and_text_stay_inferred(self):
        self.commit({"glossary.md": "confirmは確定を意味する。\n", "orders.py": ORDERS,
                     "ship.py": "def send(order):\n    # confirm must come first\n    return order\n"})
        self.approve([self.entry("term", "confirm", "受注", self.lines("glossary.md", 1, 1))])
        result = self.trace(id="term")
        found = {(r["symbol"], r["basis"], r["state"]) for r in self.pick(result, relation="name_candidate")}
        self.assertEqual(found, {("confirm", "same_name", "inferred"), ("send", "text_match", "inferred")})
        self.assertFalse(self.pick(result, relation="evidence_in_definition"))
        self.assertIn({"reason": "no_confirmed_definition", "knowledge": "term"}, result["unresolved"])

    def test_a_candidate_that_another_area_owns_is_counted_not_linked(self):
        self.commit({"glossary.md": "confirm\n", "billing.py": BILLING})
        self.approve([
            self.entry("order-term", "confirm", "受注", self.lines("glossary.md", 1, 1)),
            self.entry("bill-rule", "締め", "請求", self.lines("billing.py", 2, 2), "rule")])
        result = self.trace(id="order-term")
        self.assertFalse(self.pick(result, relation="name_candidate"))
        self.assertEqual(result["excluded_other_context"], 1)

    def test_changed_evidence_makes_only_its_own_link_old(self):
        self.shop()
        self.commit({"orders.py": ORDERS.replace("fixed", "ready")})
        for query in ({"id": "order-rule"}, {"paths": ["orders.py"]}, {"symbol": "confirm", "path": "orders.py"}):
            result = self.trace(**query)
            old, = self.pick(result, knowledge="order-rule", relation="evidence_in_definition")
            self.assertEqual((old["state"], old["basis"], old["symbol"]),
                             ("needs_recheck", "evidence_lines_changed", "confirm"))
            self.assertNotEqual(old["location"]["revision"], result["revision"])
            self.assertFalse(self.pick(result, relation="evidence_in_definition", state="confirmed"))
        other = self.trace(id="bill-rule")
        self.assertEqual(len(self.pick(other, relation="evidence_in_definition", state="confirmed")), 1)
        self.assertEqual(other["counts"]["needs_recheck"], 0)

    def test_a_reused_name_or_a_moved_file_is_not_linked_again(self):
        self.commit({"orders.py": ORDERS})
        self.approve([self.entry("rule", "confirm", "受注", self.lines("orders.py", 1, 2), "rule")])
        renamed = ORDERS.replace("confirm", "settle") + "\n\ndef confirm(flag):\n    return bool(flag)\n"
        self.commit({"orders.py": renamed})
        result = self.trace(id="rule")
        self.assertEqual({r["state"] for r in result["relations"]}, {"needs_recheck"})
        self.assertEqual(self.pick(result, relation="evidence_in_definition")[0]["location"]["start"], 1)
        self.commit({"orders.py": None, "moved.py": ORDERS})
        result = self.trace(id="rule")
        self.assertEqual({r["basis"] for r in self.pick(result, state="needs_recheck")}, {"path_missing"})
        self.assertFalse(self.pick(result, state="confirmed"))
        gone = self.trace(paths=["orders.py"])
        self.assertEqual(gone["targets"], [{"path": "orders.py", "state": "not_in_commit"}])
        self.assertEqual(gone["counts"]["needs_recheck"], 2)

    def test_old_evidence_keeps_every_reverse_query_open(self):
        self.commit({"orders.py": ORDERS, "api.py": API})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        self.assertTrue(self.trace(paths=["api.py"])["scope_complete"])
        old = {"reason": "knowledge_needs_recheck", "knowledge": "rule", "path": "orders.py"}
        # An unrelated line, then a move: the callers and the new file can no longer be followed.
        self.commit({"orders.py": ORDERS + "\nLIMIT = 3\n"})
        edited = [self.trace(**q) for q in ({"paths": ["api.py"]}, {"symbol": "post_order"}, {"id": "rule"})]
        self.commit({"orders.py": None, "sales.py": ORDERS, "api.py": API.replace("orders", "sales")})
        moved = [self.trace(**q) for q in ({"paths": ["api.py"]}, {"paths": ["sales.py"]}, {"symbol": "confirm"})]
        for result in edited + moved:
            self.assertFalse(result["scope_complete"])
            self.assertNotEqual(result["status"], "none_in_analyzed_scope")
            self.assertIn(old, result["unresolved"])

    def test_old_evidence_beside_current_evidence_is_named(self):
        self.commit({"orders.py": ORDERS, "sales.py": ORDERS})
        first = self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")
        self.approve([first])
        self.approve([dict(first, evidence=self.lines("sales.py", 2, 2))])
        self.commit({"sales.py": ORDERS + "\nLIMIT = 3\n"})
        result = self.trace(id="rule")
        self.assertEqual({r["state"] for r in result["relations"]}, {"confirmed", "needs_recheck"})
        self.assertFalse(result["scope_complete"])

    def test_lines_added_above_the_evidence_need_a_new_check(self):
        self.commit({"orders.py": ORDERS})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        self.commit({"orders.py": ORDERS + "\nLIMIT = 3\n"})
        self.assertEqual({r["basis"] for r in self.trace(id="rule")["relations"]}, {"file_changed"})

    def test_withdrawn_knowledge_shows_its_old_link(self):
        self.commit({"orders.py": ORDERS})
        entry = self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")
        self.approve([entry])
        source, = domain_knowledge.committed(Repository(self.root))["nodes"][0]["sources"]
        self.approve([dict(entry, status="withdrawn", withdraw_sources=[source])])
        for query in ({"id": "rule"}, {"paths": ["orders.py"]}):
            result = self.trace(**query)
            self.assertEqual({(r["state"], r["basis"]) for r in result["relations"]},
                             {("needs_recheck", "knowledge_withdrawn")})
            # Knowledge that no longer applies leaves no link to look for elsewhere.
            self.assertNotIn("knowledge_needs_recheck", {u["reason"] for u in result["unresolved"]})

    def test_a_statement_or_a_dynamic_call_does_not_invent_an_implementation(self):
        self.commit({"orders.py": ORDERS, "run.py": "import orders\n\n\ndef go(name, order):\n"
                     "    orders.confirm(order)\n    return getattr(orders, name)(order)\n"})
        self.approve([
            self.entry("spoken", "出荷許可", "受注", {"user_quote": "秘密の発言です"}, "decision", "秘密の発言です"),
            self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        spoken = self.trace(id="spoken")
        self.assertEqual([r["relation"] for r in spoken["relations"]], ["user_statement"])
        self.assertEqual(spoken["status"], "unknown")
        self.assertNotIn("秘密の発言", json.dumps(spoken, ensure_ascii=False))
        rule = self.trace(id="rule")
        self.assertFalse(self.pick(rule, relation="referenced_by"))
        self.assertIn({"reason": "attribute_reference", "path": "run.py", "line": 5, "symbol": "confirm"},
                      rule["unresolved"])
        self.assertEqual((rule["scope_complete"], rule["analysis"]["dynamic_calls"]), (False, 1))

    def test_a_reexported_name_is_reported_as_unresolved(self):
        self.commit({"orders.py": ORDERS, "shop.py": "from orders import confirm\n",
                     "api.py": API.replace("orders", "shop")})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        result = self.trace(id="rule")
        self.assertFalse(self.pick(result, relation="referenced_by"))
        self.assertIn("api.py", {u.get("path") for u in result["unresolved"]})

    def test_a_renamed_reexport_is_reported_from_both_ends(self):
        self.commit({"orders.py": ORDERS, "shop.py": "from orders import confirm as c\n",
                     "front.py": "from shop import c as settle\n",
                     "api.py": "from front import settle\n\n\ndef f(order):\n    return settle(order)\n",
                     "direct.py": "from orders import confirm as c\n\n\ndef g(order):\n    return c(order)\n",
                     "view.py": "import shop\n\n\ndef h(order):\n    return shop.c(order)\n"})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        result = self.trace(id="rule")
        self.assertFalse(result["scope_complete"])
        self.assertEqual({(u["reason"], u["path"]) for u in result["unresolved"]}, {
            ("import_not_followed", "shop.py"), ("import_not_followed", "front.py"),
            ("import_not_followed", "api.py"), ("unresolved_reference", "api.py"),
            ("attribute_reference", "view.py")})
        self.assertEqual({r["symbol"] for r in self.pick(result, relation="referenced_by")}, {"g"})
        for path in ("shop.py", "front.py", "api.py", "view.py"):
            self.assertEqual((path, self.trace(paths=[path])["status"]), (path, "unknown"))

    def test_an_assigned_name_is_reported_and_a_wrapper_is_a_stated_limit(self):
        use = "from shop import settle\n\n\ndef f(order):\n    return settle(order)\n"
        for source in ("from orders import confirm\nsettle = confirm\n", "import orders\nsettle = orders.confirm\n",
                       "from orders import confirm\nsettle: object = confirm\n"):
            with self.subTest(source=source):
                self.commit({"orders.py": ORDERS, "shop.py": source, "api.py": use})
                if not (self.root / domain_knowledge.PATH).exists():
                    self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
                self.assertEqual(self.trace(paths=["api.py"])["status"], "unknown")
                gaps = {(u["reason"], u.get("path")) for u in self.trace(id="rule")["unresolved"]}
                self.assertIn(("unresolved_reference", "api.py"), gaps)
                self.assertNotIn(("import_not_followed", "shop.py"), gaps)
        self.commit({"api.py": "import orders\n\n\ndef f(order):\n    return orders. confirm(order)\n"})
        self.assertEqual(self.trace(paths=["api.py"])["status"], "unknown")
        # Assignments that rename something else leave no gap.
        self.commit({"shop.py": "LIMIT = 3\nsettle = LIMIT\n", "api.py": use})
        self.assertEqual(self.trace(paths=["api.py"])["status"], "none_in_analyzed_scope")
        for word, form in (("wrapper", "\n\ndef settle(order):\n    return confirm(order)\n"),
                           ("partial(", "from functools import partial\nsettle = partial(confirm)\n"),
                           ("decorator", "\n\n@confirm\ndef settle(order):\n    return order\n"),
                           ("conditional", "settle = confirm if confirm else None\n"),
                           ("tuple", "settle, other = confirm, 1\n"), (":=", "(settle := confirm)\n")):
            with self.subTest(form=form):
                self.commit({"shop.py": "from orders import confirm\n" + form})
                result = self.trace(paths=["api.py"])
                self.assertEqual(result["status"], "none_in_analyzed_scope")
                self.assertTrue(any(word in limit for limit in result["limits"]))

    def test_an_assigned_name_with_its_own_evidence_is_linked(self):
        self.commit({"orders.py": "BASE = 3\nLIMIT = BASE\n",
                     "api.py": "from orders import LIMIT\n\n\ndef f():\n    return LIMIT\n"})
        self.approve([self.entry("rule", "上限", "受注", self.lines("orders.py", 2, 2), "rule")])
        result = self.trace(id="rule")
        self.assertEqual({r["symbol"] for r in self.pick(result, relation="referenced_by")}, {"f"})
        self.assertEqual((result["unresolved"], result["scope_complete"]), ([], True))

    def test_evidence_inside_a_multi_line_assignment_finds_its_variable(self):
        use = "from orders import LIMIT\n\n\ndef f():\n    return LIMIT\n"
        for form in ("LIMIT = (\n    3\n)\n", "LIMIT: int = (\n    3\n)\n"):
            with self.subTest(form=form):
                self.commit({"orders.py": form, "api.py": use})
                self.approve([self.entry("rule", "上限", "受注", self.lines("orders.py", 2, 2), "rule")])
                forward = self.trace(id="rule")
                link, = self.pick(forward, relation="evidence_in_definition", state="confirmed")
                self.assertEqual((link["symbol"], link["location"]["start"], link["location"]["end"]), ("LIMIT", 1, 3))
                self.assertEqual({r["symbol"] for r in self.pick(forward, relation="referenced_by")}, {"f"})
                for query in ({"paths": ["api.py"]}, {"symbol": "LIMIT", "path": "orders.py"}):
                    self.assertIn(link, self.trace(**query)["relations"])
                # The old revision is read in the same way.
                self.commit({"orders.py": form.replace("3", "4")})
                old = self.pick(self.trace(id="rule"), relation="evidence_in_definition", state="needs_recheck")
                self.assertEqual({r["symbol"] for r in old}, {"LIMIT"})
                self.commit({domain_knowledge.PATH: None})

    def test_evidence_that_no_single_definition_holds_keeps_its_callers_open(self):
        high = "from orders import HIGH\n\n\ndef f():\n    return HIGH\n"
        cases = {"two functions": (ORDERS + "\ndef other():\n    return 2\n", 1, 6, API),
                 "detached comment": ("# orders ship\n\n" + ORDERS, 1, 1, API),
                 "comment at another indent": ("    # orders ship\n" + ORDERS, 1, 1, API),
                 "inside a string": ('NOTE = """\n# orders ship"""\n' + ORDERS, 1, 3, API),
                 "attribute": ("# orders ship\n\n" + ORDERS, 1, 1, "import orders\nRUN = [orders.confirm]\n"),
                 "import only": ("# orders ship\n\n" + ORDERS, 1, 1, "from orders import confirm\n"),
                 "comment behind code": ("if True: # orders ship\n         def confirm(order):\n             return order\n",
                                         1, 1, API),
                 "interpreter line": ("#!/usr/bin/env python3\n" + ORDERS, 1, 1, API),
                 "shared lines": ("LOW = HIGH = (\n    3\n)\n", 2, 2, high),
                 "shared line": ("LOW = HIGH = 3\n", 1, 1, high),
                 "tuple": ("LOW, HIGH = (\n    3,\n    4,\n)\n", 2, 3, high),
                 "nested name": ("LOW = (\n    (HIGH := 3)\n)\n", 2, 2, high)}
        free = "def free():\n    return 1\n"
        for name, (text, start, end, caller) in cases.items():
            with self.subTest(case=name):
                self.commit({"orders.py": text, "api.py": caller, "free.py": free})
                self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", start, end), "rule")])
                gap = {"reason": "evidence_outside_definition", "knowledge": "rule", "path": "orders.py"}
                for query in ({"paths": ["api.py"]}, {"paths": ["orders.py"]}, {"id": "rule"}):
                    result = self.trace(**query)
                    self.assertIn(gap, result["unresolved"])
                    self.assertFalse(result["scope_complete"])
                    self.assertFalse(self.pick(result, relation="evidence_in_definition"))
                self.assertEqual(self.trace(paths=["api.py"])["status"], "unknown")
                # A file that uses no name of orders.py cannot call anything the evidence is about.
                other = self.trace(paths=["free.py"])
                self.assertEqual((other["status"], other["scope_complete"]), ("none_in_analyzed_scope", True))
                self.commit({domain_knowledge.PATH: None, "orders.py": "", "api.py": ""})

    def test_a_confirmed_link_does_not_bring_gaps_of_unrelated_files(self):
        """One quote lies in a definition, the other one outside every definition of another file."""
        self.commit({"orders.py": ORDERS, "loose.py": "# note\n\nprint(1)\n", "free.py": "X = 1\n"})
        for start, path in ((2, "orders.py"), (1, "loose.py")):
            self.approve([self.entry("rule", "規則", "受注", self.lines(path, start, start), "rule")])
        gap = {"reason": "evidence_outside_definition", "knowledge": "rule", "path": "loose.py"}
        for query in ({"id": "rule"}, {"paths": ["loose.py"]}):
            self.assertIn(gap, self.trace(**query)["unresolved"])
        for path, status in (("free.py", "none_in_analyzed_scope"), ("orders.py", "found")):
            result = self.trace(paths=[path])
            self.assertEqual((result["status"], result["scope_complete"], result["unresolved"]), (status, True, []))

    def test_decorators_and_the_comment_directly_above_belong_to_the_definition(self):
        method = "class Orders:\n    LIMIT = 3\n\n    # orders ship\n    def confirm(self):\n        return 1\n"
        cases = {"comment": ("# orders ship\n" + ORDERS, 1, 1, "confirm"),
                 "comment and code": ("# orders ship\n" + ORDERS, 1, 3, "confirm"),
                 "decorator": ("import functools\n\n\n# note\n@functools.cache\n" + ORDERS, 5, 5, "confirm"),
                 "comment above a decorator": ("import functools\n\n\n# note\n@functools.cache\n" + ORDERS, 4, 6, "confirm"),
                 "variable": ("# at most\nLIMIT = 3\n", 1, 1, "LIMIT"),
                 "method": (method, 4, 4, "Orders.confirm")}
        for name, (text, start, end, symbol) in cases.items():
            with self.subTest(case=name):
                self.commit({"orders.py": text, "api.py": f"from orders import {symbol.split('.')[0]} as used\nRUN = [used]\n"})
                self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", start, end), "rule")])
                result = self.trace(id="rule")
                self.assertEqual({r["symbol"] for r in self.pick(result, relation="evidence_in_definition")}, {symbol})
                self.assertEqual(result["unresolved"], [])
                self.commit({domain_knowledge.PATH: None, "orders.py": "", "api.py": ""})

    def test_lines_shared_by_several_assigned_names_are_not_given_to_one(self):
        self.commit({"orders.py": "LOW = HIGH = (\n    3\n)\nONE = 1\n"})
        self.approve([self.entry("both", "上限", "受注", self.lines("orders.py", 2, 2), "rule"),
                      self.entry("one", "下限", "受注", self.lines("orders.py", 4, 4), "rule")])
        self.assertFalse(self.pick(self.trace(id="both"), relation="evidence_in_definition"))
        link, = self.pick(self.trace(id="one"), relation="evidence_in_definition")
        self.assertEqual((link["symbol"], link["location"]["start"], link["location"]["end"]), ("ONE", 4, 4))

    def test_an_import_of_another_definition_with_the_same_name_is_not_a_gap(self):
        self.commit({"orders.py": ORDERS, "billing.py": BILLING, "api.py": API.replace("orders", "billing")})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        self.assertEqual(self.trace(paths=["api.py"])["status"], "none_in_analyzed_scope")

    def test_a_dynamic_call_anywhere_makes_the_scope_incomplete(self):
        self.commit({"orders.py": ORDERS, "other.py": "def free():\n    return 1\n",
                     "run.py": "def go(module, name):\n    return getattr(module, name)()\n"})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        result = self.trace(paths=["other.py"])
        self.assertEqual((result["status"], result["scope_complete"], result["unresolved"]), ("unknown", False, []))

    def test_nothing_found_is_certain_only_in_a_complete_scope(self):
        self.commit({"orders.py": ORDERS, "other.py": "def free():\n    return 1\n"})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        complete = self.trace(paths=["other.py"])
        self.assertEqual((complete["status"], complete["scope_complete"]), ("none_in_analyzed_scope", True))
        with patch.object(sources, "MAX_SOURCE_FILES", 1):
            limited = self.trace(paths=["other.py"])
        self.assertEqual((limited["status"], limited["targets"][0]["state"]), ("unknown", "not_analyzed"))
        self.assertEqual(limited["analysis"]["omitted_files"], {"file_count_limit": 1})
        for name, text, state in (("long.py", "# " + "x" * 5000 + "\n", "python_excerpt_truncated"),
                                  ("page.js", "confirm()\n", "language_not_analyzed"),
                                  ("tool.PY", "from orders import confirm\nconfirm(1)\n", "language_not_analyzed")):
            self.commit({name: text})
            result = self.trace(paths=[name])
            self.assertEqual((result["status"], result["targets"][0]["state"]), ("unknown", state))
            self.assertEqual(self.trace(paths=["other.py"])["status"], "unknown")
            self.commit({name: None})

    def test_unknown_endpoints_and_other_repositories_are_told_apart(self):
        self.commit({"orders.py": ORDERS})
        self.assertEqual(self.trace(id="rule")["status"], "knowledge_not_configured")
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        self.assertEqual(self.trace(id="missing")["status"], "knowledge_not_found")
        self.assertEqual(self.trace(paths=["none.py"])["targets"][0]["state"], "not_in_commit")
        self.assertEqual(self.trace(paths=["none.py"])["status"], "unknown")
        self.assertEqual(self.trace(symbol="absent")["targets"][0]["state"], "not_found")
        self.assertEqual(self.trace(id="rule", repository="example/shop")["status"], "repository_not_identified")
        self.git("remote", "add", "origin", "https://github.com/example/shop.git")
        self.assertEqual(self.trace(id="rule", repository="example/shop")["status"], "found")
        other = self.trace(id="rule", repository="example/other")
        self.assertEqual((other["status"], other["relations"]), ("other_repository", []))

    def test_order_and_ids_are_stable_and_a_path_counts_once(self):
        self.commit({"orders.py": ORDERS, "api.py":
                     "from orders import confirm\n\n\ndef both(a, b):\n    return confirm(a), confirm(b)\n"})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")])
        first = self.trace(id="rule")
        self.assertEqual(json.dumps(first), json.dumps(self.trace(id="rule")))
        self.assertEqual(len(self.pick(first, relation="referenced_by")), 1)
        ids = [r["id"] for r in first["relations"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_output_limit_is_reported(self):
        self.shop()
        with patch.object(knowledge_trace, "MAX_RELATIONS", 1):
            result = self.trace(id="order-rule")
        self.assertEqual(len(result["relations"]), 1)
        self.assertGreater(result["omitted_relations"], 0)

    def test_uncommitted_knowledge_is_not_used_and_bad_queries_stop(self):
        self.commit({"orders.py": ORDERS})
        self.approve([self.entry("rule", "規則", "受注", self.lines("orders.py", 2, 2), "rule")], commit=False)
        result = self.trace(id="rule")
        self.assertEqual((result["status"], result["knowledge_uncommitted"]), ("knowledge_not_configured", True))
        for query in ({}, {"id": "a", "label": "b"}, {"paths": ["../x"]}, {"paths": []}, {"path": "a.py"},
                      {"id": ""}, {"label": 3}, {"id": "a", "extra": "b"}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.trace(**query)

    def test_cli_query_changes_nothing(self):
        self.shop()
        (self.root / "orders.py").write_text("dirty\n", encoding="utf-8")

        def snapshot():
            return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(self.root.rglob("*")) if p.is_file()}

        before = snapshot()
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        for query in ({"label": "確定", "context": "受注"}, {"paths": ["orders.py"]}):
            done = subprocess.run([sys.executable, str(FACTORY), "domain", "trace", "--repo", str(self.root)],
                                  input=json.dumps(query).encode(), capture_output=True, env=environment)
            self.assertEqual(done.returncode, 0, done.stderr.decode())
            self.assertEqual(json.loads(done.stdout)["status"], "found")
        failed = subprocess.run([sys.executable, str(FACTORY), "domain", "trace", "--repo", str(self.root)],
                                input=b'{"id": "private-text", "extra": 1}', capture_output=True, env=environment)
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn(b"private-text", failed.stderr)
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
