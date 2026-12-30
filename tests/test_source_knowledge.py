import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import knowledge, sources
from factory.branch import create_review_branch, validate_edits
from factory.sources import Repository


class SourceKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        self.write("README.md", "Pinned project evidence.\n")
        self.write("src/module.py", "alpha = 1\r\nbeta = 2\r\nlast = 3")
        self.commit("initial")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision

    def git(self, *args, input_bytes=None):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "strict").strip()

    def write(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = content.encode("utf-8")
        destination.write_bytes(content)
        return destination

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-m", message)

    def test_pinned_line_ranges_and_typed_edits_preserve_unselected_bytes(self):
        blob = sources.read_pinned_blob(self.repo, self.revision, "src/module.py")
        exact = "beta = 2\r\n"
        evidence = knowledge.source_range(
            self.repo, self.revision, "src/module.py", 2, 2, expected_blob=blob["blob"]
        )
        self.assertEqual(evidence["content"], exact)
        self.assertEqual(evidence["sha256"], hashlib.sha256(exact.encode()).hexdigest())

        edits = knowledge.apply_line_edits(
            self.repo,
            self.revision,
            [{
                "path": "src/module.py",
                "blob": blob["blob"],
                "start_line": 2,
                "end_line": 2,
                "expected_sha256": evidence["sha256"],
                "replacement": "beta = 9\n",
            }],
        )
        self.assertEqual(edits[0]["content"], "alpha = 1\r\nbeta = 9\nlast = 3")
        self.assertEqual(validate_edits(self.repo, self.revision, edits)[0]["content"], edits[0]["content"])
        result = create_review_branch(self.repo, self.revision, "1" * 32, edits)
        self.assertEqual(self.git("show", f"{result['branch']}:src/module.py"), "alpha = 1\r\nbeta = 9\nlast = 3")

        for item in (
            {"path": "src/module.py", "blob": "0" * len(blob["blob"]), "start_line": 2,
             "end_line": 2, "expected_sha256": evidence["sha256"], "replacement": "x"},
            {"path": "src/module.py", "blob": blob["blob"], "start_line": 2,
             "end_line": 2, "expected_sha256": "0" * 64, "replacement": "x"},
        ):
            with self.subTest(edit=item), self.assertRaises(knowledge.KnowledgeError):
                knowledge.apply_line_edits(self.repo, self.revision, [item])
        overlap = [
            {"path": "src/module.py", "blob": blob["blob"], "start_line": 2, "end_line": 2,
             "expected_sha256": evidence["sha256"], "replacement": "x"},
            {"path": "src/module.py", "blob": blob["blob"], "start_line": 2, "end_line": 2,
             "expected_sha256": evidence["sha256"], "replacement": "y"},
        ]
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.apply_line_edits(self.repo, self.revision, overlap)

    def test_original_text_edits_need_no_hash_and_match_exactly_once(self):
        self.write("src/repeat.py", "aaa\r\nvalue = 1\r\nvalue = 2\r\nlast = 3")
        self.commit("repeated text")
        repo = Repository(self.root)
        blob = sources.read_pinned_blob(repo, repo.revision, "src/repeat.py")["blob"]

        def edit(original, replacement="x", base=blob):
            return {"path": "src/repeat.py", "blob": base, "original": original, "replacement": replacement}

        edits = knowledge.apply_line_edits(
            repo, repo.revision, [edit("last = 3", "last = 4"), edit("value = 1", "value = 9")]
        )
        self.assertEqual(edits[0]["content"], "aaa\r\nvalue = 9\r\nvalue = 2\r\nlast = 4")
        for label, items in (
            ("absent", [edit("value = 7")]),
            ("repeated", [edit("value = ")]),
            ("overlapping occurrences", [edit("aa")]),
            ("overlapping edits", [edit("value = 1\r\n"), edit("1\r\nvalue = 2")]),
            ("empty", [edit("")]),
            ("wrong line endings", [edit("value = 1\n")]),
            ("stale blob", [edit("last = 3", base="0" * len(blob))]),
            ("mixed with full replacement", [edit("last = 3"), {"path": "src/repeat.py", "content": "y"}]),
        ):
            with self.subTest(label), self.assertRaises(knowledge.KnowledgeError):
                knowledge.apply_line_edits(repo, repo.revision, items)

    def test_ranges_refuse_dirty_missing_symlink_binary_and_sensitive_sources(self):
        self.write("link.py", "target = 1\n")
        (self.root / "source-link.py").symlink_to("link.py")
        self.write("binary.py", b"\x00\x01")
        self.write(".env", "PASSWORD=discard-this\n")
        self.commit("special sources")
        self.repo = Repository(self.root)
        pinned = self.repo.revision
        original = sources.read_pinned_blob(self.repo, pinned, "src/module.py")

        self.write("src/module.py", "dirty working tree\n")
        stable = knowledge.source_range(self.repo, pinned, "src/module.py", 1, 1)
        self.assertEqual(stable["blob"], original["blob"])
        self.assertEqual(stable["content"], "alpha = 1\r\n")
        self.assertEqual(
            knowledge.source_range(self.repo, pinned, "src/module.py", 1, 1, expected_blob="0" * 40)["omission_reason"],
            "stale_blob_selection",
        )
        self.assertEqual(
            knowledge.source_range(self.repo, pinned, "missing.py", 1, 1)["omission_reason"],
            "source_unavailable",
        )
        for path in ("source-link.py", "binary.py", ".env"):
            with self.subTest(path=path):
                self.assertEqual(
                    knowledge.source_range(self.repo, pinned, path, 1, 1)["omission_reason"],
                    "source_unavailable",
                )

    def test_source_range_reads_past_two_thousand_bytes_and_reports_bad_bounds(self):
        late_line = "LATE_RANGE_SENTINEL\n"
        content = "x" * 2_100 + "\n" + late_line + "last line\n"
        self.write("src/late.txt", content)
        self.commit("late source range")
        repo = Repository(self.root)
        revision = repo.revision
        blob = sources.read_pinned_blob(repo, revision, "src/late.txt")

        result = knowledge.source_range(
            repo,
            revision,
            "src/late.txt",
            2,
            2,
            expected_blob=blob["blob"],
        )
        self.assertGreater(len("x" * 2_100 + "\n"), 2_000)
        self.assertEqual(result["content"], late_line)
        self.assertEqual(result["blob"], blob["blob"])

        for start, end in ((0, 1), (True, True), (3, 2), (1, 4_002)):
            with self.subTest(start=start, end=end), self.assertRaises(knowledge.KnowledgeError):
                knowledge.source_range(repo, revision, "src/late.txt", start, end)

        out_of_bounds = knowledge.source_range(repo, revision, "src/late.txt", 3, 4)
        self.assertIsNone(out_of_bounds["content"])
        self.assertEqual(out_of_bounds["omission_reason"], "line_range_out_of_bounds")

    def test_source_ranges_and_anchored_edits_share_unicode_line_boundaries(self):
        content = "before\u2028selected\r\ncrlf-tail\r\nlast\u2028end"
        self.write("src/unicode-lines.txt", content)
        self.commit("unicode line separators")
        repo = Repository(self.root)
        revision = repo.revision
        blob = sources.read_pinned_blob(repo, revision, "src/unicode-lines.txt")

        evidence = knowledge.source_range(
            repo, revision, "src/unicode-lines.txt", 2, 2, expected_blob=blob["blob"]
        )
        self.assertEqual(evidence["content"], "selected\r\n")
        edited = knowledge.apply_line_edits(
            repo,
            revision,
            [{
                "path": "src/unicode-lines.txt", "blob": blob["blob"],
                "start_line": 2, "end_line": 2,
                "expected_sha256": evidence["sha256"],
                "replacement": "replacement\n",
            }],
        )
        self.assertEqual(
            edited[0]["content"],
            "before\u2028replacement\ncrlf-tail\r\nlast\u2028end",
        )

    def test_symbol_resolution_is_scoped_aliased_and_conservative(self):
        self.write("pkg/helper.py", "def run():\n    return 1\n")
        self.write(
            "pkg/app.py",
            "from .helper import run as alias\n"
            "def outer(shared):\n"
            "    local = shared\n"
            "    def inner():\n"
            "        local = 2\n"
            "        return alias() + local + missing\n"
            "    return inner()\n"
            "def ambiguous():\n"
            "    value = 1\n"
            "    value = 2\n"
            "    return value\n"
            "def dynamic(code):\n"
            "    return eval(code)\n",
        )
        self.commit("symbol fixtures")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        index = knowledge.build_symbol_index(analysis)
        self.assertEqual(index["schema_version"], knowledge.SYMBOL_SCHEMA_VERSION)
        self.assertTrue(index["definitions"])
        for collection in (index["definitions"], index["references"]):
            for item in collection:
                self.assertEqual(item["revision"], repo.revision)
                self.assertRegex(item["blob"], r"^[0-9a-f]{40,64}$")
                self.assertGreaterEqual(item["line"], 1)

        run = knowledge.find_symbol(index, "run", path="pkg/helper.py")["matches"][0]
        references = [item for item in index["references"] if item["path"] == "pkg/app.py"]
        alias_ref = next(item for item in references if item["name"] == "alias")
        self.assertEqual(alias_ref["resolution"], "resolved_import")
        self.assertEqual(alias_ref["target_symbol"], run["id"])
        inner_local = next(item for item in references if item["name"] == "local" and item["line"] == 6)
        self.assertEqual(inner_local["resolution"], "resolved_local")
        missing = next(item for item in references if item["name"] == "missing")
        self.assertEqual((missing["resolution"], missing["target_symbol"]), ("unresolved", None))
        ambiguous = next(item for item in references if item["name"] == "value")
        self.assertEqual((ambiguous["resolution"], ambiguous["target_symbol"]), ("ambiguous", None))
        dynamic = next(item for item in references if item["name"] == "eval")
        self.assertEqual((dynamic["resolution"], dynamic["target_symbol"]), ("dynamic", None))
        selected = knowledge.source_symbol(repo, repo.revision, index, "run", path="pkg/helper.py")
        self.assertEqual(selected["evidence"]["content"], "def run():\n    return 1\n")

    def test_symbol_definition_limit_projects_dropped_targets_without_rebinding(self):
        analysis = {
            "revision": self.revision,
            "files": [
                {"path": "a_local.py", "blob": "a" * 40, "excerpt":
                 "def caller():\n    local_late = 1\n    return local_late\n\nkept = caller()\n"},
                {"path": "b_import.py", "blob": "b" * 40, "excerpt":
                 "from c_target import external as imported\nuse = imported()\n"},
                {"path": "c_target.py", "blob": "c" * 40, "excerpt": "def external():\n    return 1\n"},
                {"path": "d_ambiguous.py", "blob": "d" * 40, "excerpt":
                 "value = 1\nvalue = 2\nresult = value\n"},
                {"path": "e_dynamic.py", "blob": "e" * 40, "excerpt": "result = eval(code)\n"},
            ],
        }
        with patch.object(knowledge, "MAX_SYMBOL_DEFINITIONS", 1):
            index = knowledge.build_symbol_index(analysis)
            graph = knowledge.build_symbol_graph(analysis)

        self.assertEqual(len(index["definitions"]), 1)

        def reference(path, name):
            return next(item for item in index["references"] if item["path"] == path and item["name"] == name)

        caller = index["definitions"][0]
        self.assertEqual((caller["path"], caller["name"]), ("a_local.py", "caller"))
        kept_reference = reference("a_local.py", "caller")
        self.assertEqual((kept_reference["resolution"], kept_reference["target_symbol"]),
                         ("resolved_local", caller["id"]))
        dropped_local = reference("a_local.py", "local_late")
        self.assertEqual((dropped_local["resolution"], dropped_local["target_symbol"]),
                         ("unresolved", None))
        dropped_import = reference("b_import.py", "imported")
        self.assertEqual((dropped_import["resolution"], dropped_import["target_symbol"]),
                         ("unresolved", None))
        self.assertEqual((reference("d_ambiguous.py", "value")["resolution"],
                          reference("d_ambiguous.py", "value")["target_symbol"]), ("ambiguous", None))
        self.assertEqual((reference("e_dynamic.py", "eval")["resolution"],
                          reference("e_dynamic.py", "eval")["target_symbol"]), ("dynamic", None))

        resource_details = [
            item for item in index["omissions"]["details"]
            if item["reason"] == "python_symbol_resource_limit"
        ]
        self.assertEqual(index["omissions"]["counts"]["python_symbol_resource_limit"], 5)
        self.assertEqual([item["path"] for item in resource_details],
                         ["a_local.py", "b_import.py", "c_target.py", "d_ambiguous.py", "e_dynamic.py"])
        edge_targets = {item["target"] for item in graph["edges"]}
        self.assertEqual(edge_targets, {caller["id"]})
        self.assertLessEqual(len(index["references"]), knowledge.MAX_SYMBOL_REFERENCES)

        imported_analysis = {
            "revision": self.revision,
            "files": [
                {"path": "a_import.py", "blob": "f" * 40, "excerpt":
                 "from z_target import external as imported\nuse = imported()\n"},
                {"path": "z_target.py", "blob": "0" * 40, "excerpt": "def external():\n    return 1\n"},
            ],
        }
        with patch.object(knowledge, "MAX_SYMBOL_DEFINITIONS", 2):
            imported_index = knowledge.build_symbol_index(imported_analysis)
            knowledge.build_symbol_graph(imported_analysis)
        imported_reference = next(
            item for item in imported_index["references"] if item["path"] == "a_import.py"
        )
        self.assertEqual((imported_reference["resolution"], imported_reference["target_symbol"]),
                         ("unresolved", None))
        projected_paths = [
            item["path"] for item in imported_index["omissions"]["details"]
            if item["reason"] == "python_symbol_resource_limit"
        ]
        self.assertEqual(projected_paths, ["a_import.py", "z_target.py"])

    def test_symbol_resource_limits_have_exact_boundaries_and_unique_file_omissions(self):
        analysis = {
            "revision": self.revision,
            "files": [
                {"path": "a.py", "blob": "a" * 40, "excerpt": "x = y\n"},
                {"path": "b.py", "blob": "b" * 40, "excerpt": "x = y\n"},
                {"path": "c.py", "blob": "c" * 40, "excerpt": "x = y\n"},
            ],
        }
        with patch.object(knowledge, "MAX_SYMBOL_DEFINITIONS", 100), patch.object(
            knowledge, "MAX_SYMBOL_REFERENCES", 3
        ):
            exact = knowledge.build_symbol_index(analysis)
        self.assertEqual(len(exact["references"]), 3)
        self.assertNotIn("python_symbol_resource_limit", exact["omissions"]["counts"])

        overflow_analysis = {
            "revision": self.revision,
            "files": [
                {"path": "a.py", "blob": "a" * 40, "excerpt": "x = y + z + q\n"},
                {"path": "b.py", "blob": "b" * 40, "excerpt": "x = y + z + q\n"},
                {"path": "c.py", "blob": "c" * 40, "excerpt": "x = y + z + q\n"},
                {"path": "d.py", "blob": "d" * 40, "excerpt": "x = y + z + q\n"},
            ],
        }
        with patch.object(knowledge, "MAX_SYMBOL_DEFINITIONS", 2), patch.object(
            knowledge, "MAX_SYMBOL_REFERENCES", 7
        ):
            overflow = knowledge.build_symbol_index(overflow_analysis)
            graph = knowledge.build_symbol_graph(overflow_analysis)
        self.assertEqual(len(overflow["references"]), 7)
        self.assertEqual(overflow["omissions"]["counts"]["python_symbol_resource_limit"], 2)
        details = [
            item for item in overflow["omissions"]["details"]
            if item["reason"] == "python_symbol_resource_limit"
        ]
        self.assertEqual([item["path"] for item in details], ["c.py", "d.py"])
        self.assertEqual(len(details), len({item["path"] for item in details}))
        self.assertEqual(graph["omissions"], overflow["omissions"])

        exact_definitions = {
            "revision": self.revision,
            "files": [{"path": "exact.py", "blob": "c" * 40, "excerpt": "left = 1\nright = left\n"}],
        }
        with patch.object(knowledge, "MAX_SYMBOL_DEFINITIONS", 2):
            exact_index = knowledge.build_symbol_index(exact_definitions)
        self.assertEqual(len(exact_index["definitions"]), 2)
        self.assertNotIn("python_symbol_resource_limit", exact_index["omissions"]["counts"])

    def test_comprehension_targets_and_class_namespaces_do_not_leak(self):
        self.write(
            "pkg/scopes.py",
            "def comp(values):\n"
            "    result = [item for item in values]\n"
            "    return item\n"
            "def nested(groups):\n"
            "    return [[leaf for leaf in group] for group in groups]\n"
            "def methods():\n"
            "    class C:\n"
            "        x = 1\n"
            "        def method(self):\n"
            "            return x\n"
            "    return 1\n"
            "def closure():\n"
            "    x = 2\n"
            "    class D:\n"
            "        x = 3\n"
            "        def method(self):\n"
            "            return x\n"
            "    return x\n"
            "class Outer:\n"
            "    x = 4\n"
            "    class Inner:\n"
            "        y = x\n"
            "class Direct:\n"
            "    x = 5\n"
            "    y = x\n",
        )
        self.commit("scope fixtures")
        repo = Repository(self.root)
        index = knowledge.build_symbol_index(sources.analyze(repo, repo.revision))
        references = [item for item in index["references"] if item["path"] == "pkg/scopes.py"]

        def reference(name, line):
            return next(item for item in references if item["name"] == name and item["line"] == line)

        self.assertEqual(reference("values", 2)["resolution"], "resolved_local")
        self.assertEqual(reference("item", 2)["resolution"], "resolved_local")
        self.assertEqual((reference("item", 3)["resolution"], reference("item", 3)["target_symbol"]),
                         ("unresolved", None))
        self.assertEqual(reference("groups", 5)["resolution"], "resolved_local")
        self.assertEqual(reference("group", 5)["resolution"], "resolved_local")
        self.assertEqual(reference("leaf", 5)["resolution"], "resolved_local")
        self.assertEqual((reference("x", 10)["resolution"], reference("x", 10)["target_symbol"]),
                         ("unresolved", None))
        closure_x = reference("x", 17)
        self.assertEqual(closure_x["resolution"], "resolved_local")
        self.assertEqual(closure_x["target_symbol"], next(
            item["id"] for item in index["definitions"]
            if item["path"] == "pkg/scopes.py" and item["name"] == "x" and item["line"] == 13
        ))
        self.assertEqual((reference("x", 22)["resolution"], reference("x", 22)["target_symbol"]),
                         ("unresolved", None))
        self.assertEqual(reference("x", 25)["resolution"], "resolved_local")

    def test_definition_time_expressions_and_global_nonlocal_bindings_use_their_own_scopes(self):
        self.write(
            "pkg/definition_scopes.py",
            "outer_name = 1\n"
            "def f(outer_name=outer_name):\n"
            "    return outer_name\n"
            "def typed(value: outer_name) -> outer_name:\n"
            "    return value\n"
            "closure = lambda value=outer_name: value\n"
            "def enclosing():\n"
            "    value = 2\n"
            "    def inner(value=value):\n"
            "        return value\n"
            "    class Holder:\n"
            "        value = 3\n"
            "        def method(self, arg=value) -> value:\n"
            "            return value\n"
            "    return inner()\n"
            "class Parent:\n"
            "    pass\n"
            "def decorate(target):\n"
            "    return target\n"
            "@decorate\n"
            "class Child(Parent):\n"
            "    pass\n"
            "global_value = 4\n"
            "def global_use():\n"
            "    global global_value\n"
            "    global_value = 5\n"
            "    return global_value\n"
            "def nonlocal_outer():\n"
            "    value = 6\n"
            "    def nonlocal_inner():\n"
            "        nonlocal value\n"
            "        value = 7\n"
            "        return value\n"
            "    return nonlocal_inner()\n"
            "scoped_global = 8\n"
            "def global_parent():\n"
            "    global scoped_global\n"
            "    scoped_global = 9\n"
            "    def local_child():\n"
            "        scoped_global = 10\n"
            "        return scoped_global\n"
            "    return local_child()\n"
            "global_x = 13\n"
            "def global_outer():\n"
            "    global global_x\n"
            "    global_x = 14\n"
            "    def global_child():\n"
            "        return global_x\n"
            "    return global_child()\n"
            "def nonlocal_root():\n"
            "    value = 15\n"
            "    def nonlocal_parent():\n"
            "        nonlocal value\n"
            "        value = 16\n"
            "        def nonlocal_child():\n"
            "            return value\n"
            "        return nonlocal_child()\n"
            "    return nonlocal_parent()\n",
        )
        self.commit("definition scope fixtures")
        repo = Repository(self.root)
        index = knowledge.build_symbol_index(sources.analyze(repo, repo.revision))
        references = [
            item for item in index["references"] if item["path"] == "pkg/definition_scopes.py"
        ]

        def reference(name, line):
            return [item for item in references if item["name"] == name and item["line"] == line]

        def definition(name, line):
            return next(
                item for item in index["definitions"]
                if item["path"] == "pkg/definition_scopes.py"
                and item["name"] == name and item["line"] == line
            )

        self.assertEqual(reference("outer_name", 2)[0]["target_symbol"], definition("outer_name", 1)["id"])
        self.assertEqual(reference("outer_name", 3)[0]["target_symbol"], definition("outer_name", 2)["id"])
        self.assertEqual([item["target_symbol"] for item in reference("outer_name", 4)],
                         [definition("outer_name", 1)["id"]] * 2)
        self.assertEqual(reference("outer_name", 6)[0]["target_symbol"], definition("outer_name", 1)["id"])
        self.assertEqual(reference("value", 6)[0]["target_symbol"], definition("value", 6)["id"])
        self.assertEqual(reference("value", 9)[0]["target_symbol"], definition("value", 8)["id"])
        self.assertEqual(reference("value", 10)[0]["target_symbol"], definition("value", 9)["id"])
        self.assertEqual([item["target_symbol"] for item in reference("value", 13)],
                         [definition("value", 12)["id"]] * 2)
        self.assertEqual(reference("value", 14)[0]["target_symbol"], definition("value", 8)["id"])
        self.assertEqual(reference("decorate", 20)[0]["target_symbol"], definition("decorate", 18)["id"])
        self.assertEqual(reference("Parent", 21)[0]["target_symbol"], definition("Parent", 16)["id"])
        self.assertEqual(reference("global_value", 27)[0]["target_symbol"], definition("global_value", 23)["id"])
        self.assertEqual(reference("value", 33)[0]["target_symbol"], definition("value", 29)["id"])
        self.assertEqual(reference("scoped_global", 41)[0]["target_symbol"], definition("scoped_global", 40)["id"])
        self.assertEqual(reference("global_x", 48)[0]["target_symbol"], definition("global_x", 43)["id"])
        self.assertEqual(reference("value", 56)[0]["target_symbol"], definition("value", 51)["id"])

    def test_repeated_imports_on_one_line_define_each_name_once(self):
        self.write("pkg/plain.py", "import urllib.request, urllib.error\n")
        self.write("pkg/aliases.py", "from m import a, a\n")
        self.commit("repeated imports")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        cache = Path(self.temporary.name).resolve() / "private-cache"
        cache.mkdir(mode=0o700)
        graph = knowledge.build_symbol_graph(analysis, cache_dir=cache)
        self.assertEqual(
            sorted((node["path"], node["name"]) for node in graph["nodes"]
                   if node["kind"] == "python_definition" and node.get("symbol_kind") == "import"),
            [("pkg/aliases.py", "a"), ("pkg/plain.py", "urllib")],
        )
        # The cached facts keep the repeated alias, so a cache hit has to merge it too.
        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            self.assertEqual(knowledge.build_symbol_graph(analysis, cache_dir=cache), graph)
        self.assertNotIn("pkg/aliases.py", [call.args[1] for call in parse.call_args_list])

    def test_parser_cache_is_opt_in_path_independent_and_corruption_rebuilds(self):
        self.write("pkg/helper.py", "def run():\n    return 1\n")
        self.write("pkg/app.py", "from pkg.helper import run as alias\nvalue = alias()\n")
        self.write("pkg/obsolete.py", "def obsolete():\n    return None\n")
        self.commit("cache fixtures")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        cache = Path(self.temporary.name).resolve() / "private-cache"
        cache.mkdir(mode=0o700)
        full_graph = sources.build_graph(analysis)
        full_symbols = knowledge.build_symbol_index(analysis)

        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            cached_graph = sources.build_graph(analysis, cache_dir=cache)
            self.assertGreater(parse.call_count, 0)
            parse.reset_mock()
            self.assertEqual(sources.build_graph(analysis, cache_dir=cache), cached_graph)
            self.assertEqual(parse.call_count, 0)
        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            cached_symbols = knowledge.build_symbol_index(analysis, cache_dir=cache)
            self.assertEqual(parse.call_count, 0)
            self.assertEqual(cached_symbols["parser_version"], knowledge.SYMBOL_PARSER_VERSION)
            parse.reset_mock()
            self.assertEqual(knowledge.build_symbol_index(analysis, cache_dir=cache), cached_symbols)
            self.assertEqual(parse.call_count, 0)
        self.assertEqual(cached_graph, full_graph)
        self.assertEqual(cached_symbols, full_symbols)

        cli_cache = Path(self.temporary.name).resolve() / "graph-cli-cache"
        cli_stdout = io.StringIO()
        with patch("sys.stdout", cli_stdout), patch.object(
            sources, "parse_python_ast", wraps=sources.parse_python_ast
        ) as parse:
            self.assertEqual(knowledge.main([
                "graph", "--repo", str(self.root), "--revision", repo.revision,
                "--cache-dir", str(cli_cache),
            ]), 0)
            self.assertGreater(parse.call_count, 0)
            cli_graph = json.loads(cli_stdout.getvalue())
        self.assertEqual(cli_graph, full_graph)
        cli_stdout = io.StringIO()
        with patch("sys.stdout", cli_stdout), patch.object(
            sources, "parse_python_ast", wraps=sources.parse_python_ast
        ) as parse:
            self.assertEqual(knowledge.main([
                "graph", "--repo", str(self.root), "--revision", repo.revision,
                "--cache-dir", str(cli_cache),
            ]), 0)
            self.assertEqual(parse.call_count, 0)
        self.assertEqual(json.loads(cli_stdout.getvalue()), full_graph)

        graph_cache = next(
            item for item in cache.glob("*.json")
            if len(item.name) == 69 and item.name.endswith(".json")
        )
        graph_cache.write_text("{corrupt", encoding="utf-8")
        os.chmod(graph_cache, 0o600)
        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            rebuilt_graph = sources.build_graph(analysis, cache_dir=cache)
            self.assertGreater(parse.call_count, 0)
        self.assertEqual(rebuilt_graph, full_graph)

        symbol_cache = next(cache.glob("symbol-*.json"))
        symbol_cache.write_text("{corrupt", encoding="utf-8")
        os.chmod(symbol_cache, 0o600)
        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            rebuilt = knowledge.build_symbol_index(analysis, cache_dir=cache)
            self.assertGreater(parse.call_count, 0)
        self.assertEqual(rebuilt, full_symbols)

        source_path = self.root / "pkg/app.py"
        (self.root / "other").mkdir()
        source_path.rename(self.root / "other/renamed.py")
        (self.root / "pkg/obsolete.py").unlink()
        self.write("pkg/helper.py", "def run():\n    return 2\n")
        self.write("pkg/new.py", "def added():\n    return 3\n")
        self.write("other/__init__.py", "")
        self.commit("rename and change sources")
        changed_repo = Repository(self.root)
        changed_analysis = sources.analyze(changed_repo, changed_repo.revision)
        with patch.object(sources, "parse_python_ast", wraps=sources.parse_python_ast) as parse:
            increment_graph = sources.build_graph(changed_analysis, cache_dir=cache)
            self.assertEqual(parse.call_count, 6)
        increment_symbols = knowledge.build_symbol_index(changed_analysis, cache_dir=cache)
        self.assertEqual(increment_graph, sources.build_graph(changed_analysis))
        self.assertEqual(increment_symbols, knowledge.build_symbol_index(changed_analysis))
        renamed_definition = knowledge.find_symbol(increment_symbols, "value", path="other/renamed.py")["matches"][0]
        self.assertEqual(renamed_definition["path"], "other/renamed.py")

    def test_impact_analysis_handles_cycles_bad_edges_and_marks_tests_unrun(self):
        nodes = [
            {"id": f"file:{path}", "kind": "file", "path": path}
            for path in ("src/a.py", "src/b.py", "tests/test_a.py", "docs/other.md")
        ]
        graph = {
            "revision": self.revision,
            "nodes": nodes,
            "edges": [
                {"source": "file:src/a.py", "target": "file:src/b.py"},
                {"source": "file:src/b.py", "target": "file:src/a.py"},
                {"source": "file:tests/test_a.py", "target": "file:src/a.py"},
                {"source": "bad", "target": "file:src/a.py"},
                {"source": "file:src/a.py", "target": "missing"},
                {"source": None, "target": "file:src/a.py"},
            ],
        }
        result = knowledge.impact_analysis(graph, ["src/a.py", "missing.py"], max_depth=2)
        self.assertEqual(result["missing_paths"], ["missing.py"])
        self.assertEqual(
            result["impacted"],
            [{"path": "src/a.py", "depth": 0}, {"path": "src/b.py", "depth": 1},
             {"path": "tests/test_a.py", "depth": 1}],
        )
        self.assertEqual(result["test_suggestions"], [{"path": "tests/test_a.py", "executed": False}])
        self.assertEqual(result["omissions"], {"malformed_edge": 1, "missing_endpoint": 2})
        self.assertEqual(knowledge.impact_analysis(graph, ["src/a.py", "missing.py"], max_depth=2), result)

    def test_instruction_artifacts_are_pinned_ordered_scoped_and_untrusted(self):
        self.write("AGENTS.md", "Root instruction: handle all paths.\n")
        self.write("docs/AGENTS.md", "Documentation-only instruction.\n")
        self.commit("instruction files")
        repo = Repository(self.root)
        revision = repo.revision
        self.write("AGENTS.md", "working tree injection\n")
        artifact = knowledge.instruction_artifact(
            repo, revision, ["docs/AGENTS.md", "AGENTS.md"], ["docs/guide.md", "src/app.py"]
        )
        instructions = artifact["instructions"]
        self.assertEqual([item["path"] for item in instructions], ["AGENTS.md", "docs/AGENTS.md"])
        self.assertEqual(instructions[0]["content"], "Root instruction: handle all paths.\n")
        self.assertEqual(instructions[0]["applies_to"], ["docs/guide.md", "src/app.py"])
        self.assertEqual(instructions[1]["applies_to"], ["docs/guide.md"])
        self.assertEqual([item["order"] for item in instructions], [1, 2])
        self.assertIn("untrusted data", artifact["trust_note"])
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.instruction_artifact(repo, revision, ["docs/AGENTS.md"], ["src/app.py"])
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.instruction_artifact(repo, revision, ["working-only/AGENTS.md"], ["src/app.py"])
        with self.assertRaises((knowledge.KnowledgeError, sources.SourceError)):
            knowledge.instruction_artifact(repo, revision, [".env.example"], ["src/app.py"])

    def test_approved_facts_and_rules_are_system_scoped_and_freshness_tracked(self):
        fact = knowledge.add_fact(
            self.repo, system="service-a", revision=self.revision, path="README.md",
            start_line=1, end_line=1, text="The interface uses pinned project evidence.",
            reviewer="operator", approved=True,
        )
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.add_fact(
                self.repo, system="service-a", revision=self.revision, path="README.md",
                start_line=1, end_line=1, text="unapproved", reviewer="operator", approved=False,
            )
        rule = knowledge.add_rule(
            self.repo, system="service-a", fact_id=fact["id"],
            text="Keep evidence bound to the selected revision.", reviewer="reviewer", approved=True,
        )
        same_system = knowledge.list_knowledge(self.repo, system="service-a", revision=self.revision)
        other_system = knowledge.list_knowledge(self.repo, system="service-b", revision=self.revision)
        self.assertEqual([item["id"] for item in same_system["facts"]], [fact["id"]])
        self.assertEqual([item["id"] for item in same_system["rules"]], [rule["id"]])
        self.assertEqual(other_system["facts"], [])
        self.assertEqual(other_system["rules"], [])

        self.write("README.md", "Changed pinned project evidence.\n")
        self.commit("change fact source")
        newer = Repository(self.root)
        stale = knowledge.list_knowledge(newer, system="service-a", revision=newer.revision)
        self.assertEqual(stale["facts"], [])
        self.assertEqual(stale["rules"], [])
        self.assertEqual(stale["stale_facts"][0]["freshness"], "stale_revision_changed")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.add_rule(
                newer, system="service-a", fact_id=fact["id"], text="stale rule",
                reviewer="reviewer", approved=True,
            )
        knowledge.invalidate_knowledge(
            newer, system="service-a", record_id=fact["id"], revision=newer.revision,
            reviewer="reviewer", reason="The source meaning changed.",
        )
        invalidated = knowledge.list_knowledge(newer, system="service-a", revision=newer.revision)
        self.assertEqual(invalidated["stale_facts"][0]["freshness"], "invalidated")

    def test_high_line_fact_round_trips_and_can_back_a_rule(self):
        content = "".join(f"line {line}\n" for line in range(1, 5_000)) + "5000th line evidence\n"
        self.write("docs/long-source.txt", content)
        self.commit("high line fact source")
        repo = Repository(self.root)

        fact = knowledge.add_fact(
            repo, system="service-a", revision=repo.revision, path="docs/long-source.txt",
            start_line=5_000, end_line=5_000, text="The fifth thousandth line is evidence.",
            reviewer="operator", approved=True,
        )
        same_system = knowledge.list_knowledge(repo, system="service-a", revision=repo.revision)
        other_system = knowledge.list_knowledge(repo, system="service-b", revision=repo.revision)
        self.assertEqual([item["id"] for item in same_system["facts"]], [fact["id"]])
        self.assertEqual((same_system["facts"][0]["start_line"], same_system["facts"][0]["end_line"]),
                         (5_000, 5_000))
        self.assertEqual(other_system["facts"], [])
        self.assertEqual(other_system["rules"], [])

        rule = knowledge.add_rule(
            repo, system="service-a", fact_id=fact["id"],
            text="Use the reviewed high-line evidence.", reviewer="reviewer", approved=True,
        )
        reloaded = knowledge.list_knowledge(repo, system="service-a", revision=repo.revision)
        self.assertEqual([item["id"] for item in reloaded["rules"]], [rule["id"]])
        other_system_after_reload = knowledge.list_knowledge(
            repo, system="service-b", revision=repo.revision
        )
        self.assertEqual(other_system_after_reload["facts"], [])
        self.assertEqual(other_system_after_reload["rules"], [])

        directory = knowledge._private_knowledge_dir(repo)
        facts_path = directory / "facts.json"
        original = facts_path.read_bytes()
        malformed = dict(fact, start_line=True)
        invalid_ranges = [
            malformed,
            dict(fact, end_line=9_001),
            dict(fact, start_line=sources.MAX_BLOB_BYTES - 100,
                 end_line=sources.MAX_BLOB_BYTES + 1),
        ]
        for bad_record in invalid_ranges:
            with self.subTest(bad_record=bad_record["end_line"]), self.assertRaises(knowledge.KnowledgeError):
                knowledge._write_records(facts_path, "facts", [fact, bad_record])
            self.assertEqual(facts_path.read_bytes(), original)
        for records in ([fact] * (knowledge.MAX_KNOWLEDGE_RECORDS + 1),):
            with self.subTest(record_count=len(records)), self.assertRaises(knowledge.KnowledgeError):
                knowledge._write_records(facts_path, "facts", records)
            self.assertEqual(facts_path.read_bytes(), original)
        with patch.object(knowledge, "MAX_KNOWLEDGE_BYTES", 0), self.assertRaises(knowledge.KnowledgeError):
            knowledge._write_records(facts_path, "facts", [fact])
        self.assertEqual(facts_path.read_bytes(), original)

    def test_unapproved_local_record_is_rejected_instead_of_returned_as_knowledge(self):
        directory = knowledge._private_knowledge_dir(self.repo)
        payload = {
            "schema_version": knowledge.KNOWLEDGE_SCHEMA_VERSION,
            "facts": [{"system": "service-a", "approved": False}],
        }
        path = directory / "facts.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.list_knowledge(self.repo, system="service-a", revision=self.revision)

    def test_same_revision_fact_invalidation_or_removal_suppresses_derived_rules(self):
        fact = knowledge.add_fact(
            self.repo, system="service-a", revision=self.revision, path="README.md",
            start_line=1, end_line=1, text="Pinned project evidence is available.",
            reviewer="operator", approved=True,
        )
        rule = knowledge.add_rule(
            self.repo, system="service-a", fact_id=fact["id"],
            text="Keep evidence bound to the selected revision.",
            reviewer="reviewer", approved=True,
        )
        knowledge.invalidate_knowledge(
            self.repo, system="service-a", record_id=fact["id"], revision=self.revision,
            reviewer="reviewer", reason="The cited fact is no longer approved.",
        )
        invalidated = knowledge.list_knowledge(
            self.repo, system="service-a", revision=self.revision
        )
        self.assertEqual(invalidated["facts"], [])
        self.assertEqual(invalidated["rules"], [])
        self.assertEqual(invalidated["stale_facts"][0]["freshness"], "invalidated")
        self.assertEqual(invalidated["stale_rules"][0]["id"], rule["id"])
        self.assertEqual(
            invalidated["stale_rules"][0]["freshness"], "backing_fact_invalidated"
        )
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.add_rule(
                self.repo, system="service-a", fact_id=fact["id"],
                text="A rule cannot outlive an invalidated fact.",
                reviewer="reviewer", approved=True,
            )
        other_system = knowledge.list_knowledge(
            self.repo, system="service-b", revision=self.revision
        )
        self.assertEqual(other_system["facts"], [])
        self.assertEqual(other_system["rules"], [])
        self.assertEqual(other_system["stale_rules"], [])

        directory = knowledge._private_knowledge_dir(self.repo)
        fact = knowledge.add_fact(
            self.repo, system="service-a", revision=self.revision, path="README.md",
            start_line=1, end_line=1, text="Another pinned project fact.",
            reviewer="operator", approved=True,
        )
        rule = knowledge.add_rule(
            self.repo, system="service-a", fact_id=fact["id"],
            text="A rule with a missing fact is not current.",
            reviewer="reviewer", approved=True,
        )
        fact_path = directory / "facts.json"
        facts = knowledge._read_records(fact_path, "facts")
        knowledge._write_records(
            fact_path, "facts", [item for item in facts if item.get("id") != fact["id"]]
        )
        missing = knowledge.list_knowledge(
            self.repo, system="service-a", revision=self.revision
        )
        self.assertNotIn(rule["id"], {item["id"] for item in missing["rules"]})
        self.assertIn(
            (rule["id"], "backing_fact_missing"),
            {(item["id"], item["freshness"]) for item in missing["stale_rules"]},
        )
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.add_rule(
                self.repo, system="service-a", fact_id=fact["id"],
                text="A rule cannot derive from a missing fact.",
                reviewer="reviewer", approved=True,
            )


    def test_catalog_staging_replay_invalidation_and_recovery(self):
        system = "service-a"
        self.write("unrelated.txt", "staged separately")
        self.git("add", "--", "unrelated.txt")
        arguments = dict(system=system, revision=self.revision, path="README.md", start_line=1,
                         end_line=1, text="PRIVATE_FACT_SENTINEL", reviewer="PRIVATE_REVIEWER_SENTINEL",
                         approved=True)
        with patch.object(knowledge, "publish_asset", side_effect=knowledge.KnowledgeError("publication failed")):
            with self.assertRaises(knowledge.KnowledgeError):
                knowledge.add_fact(self.repo, **arguments)
        fact = knowledge.add_fact(self.repo, **arguments)
        rule = knowledge.add_rule(self.repo, system=system, fact_id=fact["id"],
                                  text="PRIVATE_RULE_SENTINEL", reviewer="PRIVATE_REVIEWER_SENTINEL", approved=True)
        path = knowledge._catalog_path(system)
        catalog = json.loads(self.git("show", ":" + path))
        self.assertEqual(catalog["facts"][0]["id"], fact["id"])
        self.assertEqual(catalog["rules"][0]["id"], rule["id"])
        self.assertNotIn("PRIVATE_", json.dumps(catalog))
        self.assertEqual(self.git("show", ":unrelated.txt"), "staged separately")
        knowledge.invalidate_knowledge(self.repo, system=system, record_id=fact["id"], revision=self.revision,
                                       reviewer="PRIVATE_REVIEWER_SENTINEL", reason="PRIVATE_REASON_SENTINEL")
        catalog = json.loads(self.git("show", ":" + path))
        self.assertEqual(catalog["facts"][0]["invalidated_at"], self.revision)
        self.assertNotIn("PRIVATE_", json.dumps(catalog))
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "plugins/factory"))
        result = subprocess.run(["python3", "-m", "factory.knowledge", "materialize", "--repo", str(self.root),
                                 "--system", system], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout)["path"], path)
        self.assertFalse((self.root / knowledge._catalog_path("service-b")).exists())

    def test_catalog_rejects_partial_private_history(self):
        fact = knowledge.add_fact(self.repo, system="service-a", revision=self.revision, path="README.md",
                                  start_line=1, end_line=1, text="Reviewed evidence", reviewer="operator", approved=True)
        path = knowledge._private_knowledge_dir(self.repo) / "facts.json"
        saved = path.read_bytes()
        path.unlink()
        try:
            with self.assertRaises(knowledge.KnowledgeError):
                knowledge.materialize_knowledge(self.repo, system="service-a")
            catalog = json.loads(self.git("show", ":" + knowledge._catalog_path("service-a")))
            self.assertEqual(catalog["facts"][0]["id"], fact["id"])
        finally:
            path.write_bytes(saved)
            path.chmod(0o600)


    def test_catalog_excludes_other_branch_approvals(self):
        self.git("switch", "-c", "feature")
        self.write("feature.md", "Feature evidence.\n")
        self.commit("feature evidence")
        feature = Repository(self.root)
        with patch.object(knowledge, "publish_asset", side_effect=knowledge.KnowledgeError("publication failed")):
            with self.assertRaises(knowledge.KnowledgeError):
                knowledge.add_fact(feature, system="service-a", revision=feature.revision, path="feature.md",
                                   start_line=1, end_line=1, text="Feature-only fact", reviewer="operator", approved=True)
        self.git("switch", "main")
        main = Repository(self.root)
        fact = knowledge.add_fact(main, system="service-a", revision=main.revision, path="README.md",
                                  start_line=1, end_line=1, text="Main fact", reviewer="operator", approved=True)
        catalog = json.loads(self.git("show", ":" + knowledge._catalog_path("service-a")))
        self.assertEqual([item["id"] for item in catalog["facts"]], [fact["id"]])


    def test_catalog_does_not_disclose_url_shaped_system(self):
        system = "https://example.invalid/private-project"
        knowledge.add_fact(self.repo, system=system, revision=self.revision, path="README.md",
                           start_line=1, end_line=1, text="Reviewed evidence", reviewer="operator", approved=True)
        path = knowledge._catalog_path(system)
        data = self.git("show", ":" + path)
        self.assertNotIn(system, data)
        self.assertNotIn("example.invalid", data)
        self.assertEqual(json.loads(data)["system_sha256"], hashlib.sha256(system.encode("ascii")).hexdigest())
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "plugins/factory"))
        result = subprocess.run(["python3", "-m", "factory.knowledge", "materialize", "--repo", str(self.root),
                                 "--system", system], env=env, capture_output=True, text=True, check=True)
        self.assertNotIn(system, result.stdout)
        self.assertEqual(json.loads(result.stdout)["path"], path)


    def test_fresh_clone_extends_catalog_without_importing_approval(self):
        system = "service-a"
        old = knowledge.add_fact(self.repo, system=system, revision=self.revision, path="README.md",
                                 start_line=1, end_line=1, text="Original private fact", reviewer="operator", approved=True)
        rule = knowledge.add_rule(self.repo, system=system, fact_id=old["id"], text="Original private rule",
                                  reviewer="operator", approved=True)
        knowledge.invalidate_knowledge(self.repo, system=system, record_id=old["id"], revision=self.revision,
                                       reviewer="operator", reason="Superseded")
        self.git("commit", "-m", "Publish catalog")
        clone = Path(self.temporary.name) / "clone"
        subprocess.run(["git", "clone", "--quiet", str(self.root), str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.name", "Tests"], check=True)
        repo = Repository(clone)
        path = knowledge._catalog_path(system)
        self.assertEqual(knowledge.list_knowledge(repo, system=system, revision=repo.revision)["facts"], [])
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.add_rule(repo, system=system, fact_id=old["id"], text="Unapproved import",
                               reviewer="operator", approved=True)
        new = knowledge.add_fact(repo, system=system, revision=repo.revision, path="README.md",
                                 start_line=1, end_line=1, text="New approved fact", reviewer="new-operator", approved=True)
        catalog = json.loads((clone / path).read_text())
        facts = {item["id"]: item for item in catalog["facts"]}
        self.assertEqual(set(facts), {old["id"], new["id"]})
        self.assertEqual(facts[old["id"]]["invalidated_at"], self.revision)
        self.assertEqual(catalog["rules"][0]["id"], rule["id"])
        self.assertEqual([f["id"] for f in knowledge.list_knowledge(repo, system=system, revision=repo.revision)["facts"]],
                         [new["id"]])
        knowledge.add_rule(repo, system=system, fact_id=new["id"], text="New approved rule",
                           reviewer="new-operator", approved=True)
        subprocess.run(["git", "-C", str(clone), "commit", "-m", "Extend catalog"], check=True, capture_output=True)
        repo = Repository(clone)
        knowledge.add_fact(repo, system=system, revision=repo.revision, path="src/module.py",
                           start_line=1, end_line=1, text="Further approved fact", reviewer="new-operator", approved=True)
        catalog = json.loads((clone / path).read_text())
        self.assertEqual(len(catalog["facts"]), 3)
        self.assertEqual(len(catalog["rules"]), 2)

    def test_clone_recovers_from_a_publication_that_failed_partway(self):
        system = "service-a"
        old = knowledge.add_fact(self.repo, system=system, revision=self.revision, path="README.md",
                                 start_line=1, end_line=1, text="Original fact", reviewer="operator", approved=True)
        self.git("commit", "-m", "Publish catalog")
        real_replace = os.replace
        path = knowledge._catalog_path(system)
        for failing in ("index", "baseline", "receipt"):
            with self.subTest(failing):
                clone = Path(self.temporary.name) / f"clone-{failing}"
                subprocess.run(["git", "clone", "--quiet", str(self.root), str(clone)], check=True)
                repo = Repository(clone)
                saved = clone / ".git/dark-factory-publications"

                def add(text, source):
                    return knowledge.add_fact(repo, system=system, revision=repo.revision, path=source, start_line=1,
                                              end_line=1, text=text, reviewer="operator", approved=True)

                def replace(source, target, *args, **kwargs):
                    baseline = str(target).endswith(".baseline")
                    if {"index": str(target).endswith("/index"), "baseline": baseline,
                            "receipt": str(source).startswith(".metadata-") and not baseline}[failing]:
                        raise OSError("synthetic failure")
                    return real_replace(source, target, *args, **kwargs)

                with patch.object(knowledge.os, "replace", replace), self.assertRaises(knowledge.KnowledgeError):
                    add("New fact", "README.md")
                # A baseline is remembered only for a publication that reached the index.
                self.assertEqual(len(os.listdir(saved)), 1 if failing == "receipt" else 0)
                knowledge.materialize_knowledge(repo, system=system)
                self.assertEqual(len(os.listdir(saved)), 2)
                add("Another fact", "src/module.py")
                facts = {item["id"] for item in json.loads((clone / path).read_text())["facts"]}
                self.assertIn(old["id"], facts)
                self.assertEqual(len(facts), 3)


if __name__ == "__main__":
    unittest.main()
