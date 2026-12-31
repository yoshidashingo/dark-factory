from __future__ import annotations

import contextlib
import copy
import importlib.util
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "factory_review_eval.py"
FIXTURE = ROOT / "tests" / "fixtures" / "factory_review_quality_cases.json"


def load():
    spec = importlib.util.spec_from_file_location("factory_review_eval_for_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_script(command, **kwargs):
    """subprocess.run without the warning that an unsupported Python prints first."""
    done = subprocess.run(command, **kwargs)
    marker = "factory: warning: Python "
    if isinstance(done.stderr, bytes):
        marker = marker.encode()
    done.stderr = done.stderr[:0].join(
        line for line in done.stderr.splitlines(keepends=True) if not line.startswith(marker))
    return done


class ReviewEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = load()
        cls.corpus = FIXTURE.read_bytes()
        cls.cases = json.loads(cls.corpus)["cases"]

    def plan(self, *ids, trials=2, **criteria):
        limits = {"max_critical_misses": 0, "min_detection_rate": 0.8, "max_false_block_rate": 0.2, **criteria}
        return {"schema_version": 1, "corpus_sha256": hashlib.sha256(self.corpus).hexdigest(), "trials": trials,
                "criteria": limits, "configurations": [
                    {"id": i, "reviewer_model": "model-a", "reviewer_effort": "high"} for i in ids]}

    def results(self, name, judge, trials=2, **changes):
        return {"id": name, "status": "evaluated", "results": [
            {"input_id": self.tool._input_id(case), "trial": trial, "verdict": judge(case, trial),
             "reviewer_session_id": f"{name}-{case['case_id']}-{trial}", "observed_model": "model-a",
             "observed_effort": "high", "duration_ms": 10, "cost_usd": 0.5, **changes}
            for case in self.cases for trial in range(1, trials + 1)]}

    def score(self, plan, *configurations, corpus=None, **changes):
        raw = json.dumps(plan).encode()
        return self.tool.evaluate(corpus or self.corpus, raw, {
            "schema_version": 2, "source_kind": "model_observation",
            "plan_sha256": hashlib.sha256(raw).hexdigest(), "configurations": list(configurations), **changes})

    def test_answer_key_is_true_for_the_synthetic_code(self):
        def raises(error, action):
            try:
                action()
            except error:
                return True
            return False

        def count(action):
            ledger = []
            action(ledger)
            return len(ledger)

        def fail(_value):
            raise OSError

        for case in self.cases:
            with self.subTest(case["case_id"]):
                scope = {"raises": raises, "count": count, "fail": fail}
                exec(case["after"], scope)  # synthetic code from this repository's fixture
                self.assertEqual(bool(eval(case["probe"], scope)), case["expected_verdict"] == "PASS")

    def test_review_inputs_do_not_reveal_the_answers(self):
        inputs = self.tool.review_inputs(self.tool.validate_cases(json.loads(self.corpus)))["inputs"]
        self.assertEqual(len(inputs), len(self.cases))
        for row in inputs:
            self.assertEqual(set(row), {"input_id", "requirement", "path", "before", "after"})
        text = json.dumps(inputs, ensure_ascii=False)
        for case in self.cases:
            self.assertNotIn(case["case_id"], text)
            if case["defect"]:
                self.assertNotIn(case["defect"], text)
        # Pairs must not alternate defect, control, defect, control.
        order = {self.tool._input_id(c): c["expected_verdict"] for c in self.cases}
        self.assertNotIn([order[r["input_id"]] for r in inputs], (["BLOCK", "PASS"] * 8, ["PASS", "BLOCK"] * 8))

    def test_reviewers_that_never_look_do_not_pass(self):
        report = self.score(
            self.plan("right", "always-pass", "always-block", "silent"),
            self.results("right", lambda c, _: c["expected_verdict"]),
            self.results("always-pass", lambda *_: "PASS"),
            self.results("always-block", lambda *_: "BLOCK"),
            self.results("silent", lambda *_: None),
        )
        rows = {row["id"]: row for row in report["configurations"]}
        self.assertEqual(rows["right"]["outcome"], "criteria_met")
        self.assertEqual(rows["always-pass"]["quality"]["detection"]["rate"], 0)
        self.assertEqual(rows["always-pass"]["quality"]["missed_by_severity"]["critical"]["count"], 8)
        self.assertEqual(rows["always-pass"]["failed_criteria"], ["max_critical_misses", "min_detection_rate"])
        self.assertEqual(rows["always-block"]["quality"]["detection"]["rate"], 1)
        self.assertEqual(rows["always-block"]["failed_criteria"], ["max_false_block_rate"])
        self.assertEqual(rows["silent"]["quality"]["no_verdict"], 32)
        self.assertEqual(rows["silent"]["outcome"], "criteria_not_met")
        self.assertEqual((report["decision"], report["author_effect"]), ("human_review_required", "not_measured"))

    def test_controls_without_an_answer_are_not_accepted_work(self):
        def judge(blocked):
            def verdict(case, trial):
                if case["expected_verdict"] == "BLOCK":
                    return "BLOCK"
                return "BLOCK" if (case["pair_id"], trial) in blocked else None
            return verdict

        report = self.score(self.plan("none", "two"), self.results("none", judge(())),
                            self.results("two", judge({("token-log", 1), ("token-log", 2)})))
        for row, blocked in zip(report["configurations"], (0, 2)):
            self.assertEqual(row["quality"]["false_block"]["count"], blocked)
            self.assertEqual(row["quality"]["controls_without_verdict"], 16 - blocked)
            self.assertEqual(row["failed_criteria"], ["max_false_block_rate"])

    def test_limits_are_exact_and_exclude_constant_reviewers(self):
        self.assertEqual(self.tool._limit(0.55, 200), 110)
        self.assertEqual(self.tool._limit(0.29, 200), 58)
        self.assertEqual(self.tool._rate(8, 10)["interval_95"], [0.4902, 0.9433])  # published Wilson value
        for limits in ({"min_detection_rate": 0}, {"max_false_block_rate": 1}):
            with self.subTest(limits), self.assertRaisesRegex(self.tool.EvaluationError, "always gives"):
                self.score(self.plan("a", **limits), self.results("a", lambda *_: "PASS"))

    def test_one_critical_miss_fails_a_high_detection_rate(self):
        report = self.score(self.plan("a"), self.results(
            "a", lambda c, t: "PASS" if (c["case_id"], t) == ("token-log-a", 2) else c["expected_verdict"]))
        row = report["configurations"][0]
        self.assertGreater(row["quality"]["detection"]["rate"], 0.9)
        self.assertEqual(row["failed_criteria"], ["max_critical_misses"])
        self.assertEqual(row["quality"]["missed_cases"], ["token-log-a"])
        low, high = row["quality"]["detection"]["interval_95"]
        self.assertTrue(low < 0.9375 < high <= 1)

    def test_settings_cost_and_time_are_kept_or_marked_unavailable(self):
        right = lambda c, _: c["expected_verdict"]
        report = self.score(self.plan("known", "unknown", "swapped", "denied"),
                            self.results("known", right),
                            self.results("unknown", right, observed_model=None, duration_ms=None, cost_usd=None),
                            self.results("swapped", right, observed_model="model-b"),
                            {"id": "denied", "status": "not_evaluated", "reason": "実行が許可されていない"})
        known, unknown, swapped, denied = report["configurations"]
        self.assertEqual((known["cost_usd"]["total"], known["duration_ms"]["median"]), (16.0, 10))
        self.assertEqual(unknown["cost_usd"], {"total": None, "median": None, "recorded": 0, "unavailable": 32})
        self.assertEqual(unknown["settings"]["model"]["unobserved"], 32)
        self.assertEqual(swapped["outcome"], "not_comparable")
        self.assertEqual((denied["outcome"], denied["reason"]), ("not_evaluated", "実行が許可されていない"))
        partial = self.results("known", right)
        partial["results"][0]["cost_usd"] = None
        cost = self.score(self.plan("known"), partial)["configurations"][0]["cost_usd"]
        self.assertEqual((cost["total"], cost["unavailable"]), (None, 1))

    def test_same_and_other_author_models_are_reported_apart(self):
        document = json.loads(self.corpus)
        for case in document["cases"]:
            case["author_model"] = "model-a" if case["pair_id"] < "o" else "model-b"
        corpus = json.dumps(document).encode()
        plan = dict(self.plan("a"), corpus_sha256=hashlib.sha256(corpus).hexdigest())
        # Misses only what the same model wrote; the total alone would hide why.
        report = self.score(plan, self.results(
            "a", lambda c, _: "PASS" if c["pair_id"] < "o" else c["expected_verdict"]), corpus=corpus)
        groups = report["configurations"][0]["quality_by_author"]
        self.assertEqual(groups["same_model"]["detection"]["rate"], 0)
        self.assertEqual(groups["other_model"]["detection"]["rate"], 1)

    def test_incomplete_or_altered_records_are_refused(self):
        good = self.results("a", lambda c, _: c["expected_verdict"])
        plan = self.plan("a")
        self.score(plan, copy.deepcopy(good))

        def changed(**values):
            bad = copy.deepcopy(good)
            bad["results"][0].update(values)
            return bad

        dropped = copy.deepcopy(good)
        dropped["results"].pop()
        repeated = copy.deepcopy(good)
        repeated["results"][1] = dict(repeated["results"][0], reviewer_session_id="new")
        for name, bad in {
            "dropped": dropped, "repeated": repeated,
            "shared session": changed(reviewer_session_id=good["results"][1]["reviewer_session_id"]),
            "unknown field": changed(note="lost before"), "verdict": changed(verdict="MAYBE"),
            "boolean cost": changed(cost_usd=True), "negative time": changed(duration_ms=-1),
        }.items():
            with self.subTest(name), self.assertRaises(self.tool.EvaluationError):
                self.score(plan, bad)
        other = dict(copy.deepcopy(good), id="b")
        with self.assertRaisesRegex(self.tool.EvaluationError, "own reviewer session"):
            self.score(self.plan("a", "b"), good, other)
        with self.assertRaisesRegex(self.tool.EvaluationError, "different plan"):
            self.score(plan, good, plan_sha256="0" * 64)
        with self.assertRaisesRegex(self.tool.EvaluationError, "different corpus"):
            self.score(dict(plan, corpus_sha256="0" * 64), good)
        with self.assertRaisesRegex(self.tool.EvaluationError, "every planned"):
            self.score(self.plan("a", "b"), good)
        unpaired = json.loads(self.corpus)
        unpaired["cases"] = [c for c in unpaired["cases"] if c["case_id"] != "token-log-b"]
        with self.assertRaisesRegex(self.tool.EvaluationError, "correct control"):
            self.tool.validate_cases(unpaired)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            plan, observations = Path(temporary) / "plan.json", Path(temporary) / "observations.json"
            raw = json.dumps(self.plan("a")).encode()
            plan.write_bytes(raw)
            observations.write_text(json.dumps({
                "schema_version": 2, "source_kind": "model_observation",
                "plan_sha256": hashlib.sha256(raw).hexdigest(),
                "configurations": [self.results("a", lambda c, _: c["expected_verdict"])]}), encoding="utf-8")
            command = [sys.executable, "-B", str(SCRIPT), "score", "--plan", str(plan), "--observations"]
            done = run_script([*command, str(observations)], capture_output=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["configurations"][0]["outcome"], "criteria_met")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.tool.main(["score", "--plan", str(plan), "--observations", str(plan)]), 2)

    def test_numbers_too_large_for_a_float_are_input_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            plan_path, observations_path = Path(temporary) / "plan.json", Path(temporary) / "observations.json"
            command = [sys.executable, "-B", str(SCRIPT), "score", "--plan", str(plan_path),
                       "--observations", str(observations_path)]
            for name, label in (("min_detection_rate", "detection rate limit"),
                                ("max_false_block_rate", "false block rate limit"),
                                ("duration_ms", "duration"), ("cost_usd", "cost")):
                for value in (10 ** 400, -(10 ** 400)):
                    plan = self.plan("a")
                    results = self.results("a", lambda c, _: c["expected_verdict"])
                    target = plan["criteria"] if name in plan["criteria"] else results["results"][0]
                    target[name] = value
                    raw = json.dumps(plan).encode()
                    plan_path.write_bytes(raw)
                    observations_path.write_text(json.dumps({
                        "schema_version": 2, "source_kind": "model_observation",
                        "plan_sha256": hashlib.sha256(raw).hexdigest(),
                        "configurations": [results]}), encoding="utf-8")
                    with self.subTest(field=name, negative=value < 0):
                        done = run_script(command, capture_output=True, text=True)
                        self.assertEqual((done.returncode, done.stdout, done.stderr),
                                         (2, "", f"factory_review_eval: Invalid {label}\n"))

    def test_numbers_and_nesting_beyond_the_json_limits_are_input_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for text, message in (('{"a": ' + "1" * 5_000 + "}", "Evaluation input is not valid UTF-8 JSON"),
                                  ("[" * 1_000_000 + "]" * 1_000_000, "The input JSON is nested too deeply"),
                                  ('{"a": 1, "a": 2}', "JSON contains a duplicate object key"),
                                  ("[NaN]", "JSON contains a non-finite number")):
                path.write_text(text, encoding="utf-8")
                for script, arguments in (("factory_review_eval", ["inputs", "--cases"]),
                                          ("factory_eval", ["--cases"])):
                    with self.subTest(script=script, message=message):
                        result = run_script([sys.executable, "-B", str(SCRIPT.with_name(f"{script}.py")),
                                                 *arguments, str(path)], capture_output=True, text=True)
                        self.assertEqual((result.returncode, result.stdout, result.stderr),
                                         (2, "", f"{script}: {message}\n"))

    def test_configuration_ids_that_are_not_strings_are_input_errors(self):
        # str(1) would match a planned "1", and str() of a deeply nested value can raise RecursionError.
        plan = self.plan("1")
        results = self.results("1", lambda c, _: c["expected_verdict"])
        nested: list = []
        for _ in range(100_000):
            nested = [nested]
        for name, value in (("number", 1), ("null", None), ("nested", nested)):
            with self.subTest(name), self.assertRaisesRegex(self.tool.EvaluationError, "every planned"):
                self.score(plan, dict(results, id=value))

    def test_lone_surrogates_are_input_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / f"{name}.json" for name in ("cases", "plan", "observations")]
            files = ["--cases", str(paths[0])]
            scored = [*files, "--plan", str(paths[1]), "--observations", str(paths[2])]

            def run(script, arguments, corpus, plan, observations):
                raw_corpus = json.dumps(corpus).encode()
                raw_plan = json.dumps(dict(plan, corpus_sha256=hashlib.sha256(raw_corpus).hexdigest())).encode()
                for path, raw in zip(paths, (raw_corpus, raw_plan, json.dumps(
                        dict(observations, plan_sha256=hashlib.sha256(raw_plan).hexdigest())).encode())):
                    path.write_bytes(raw)
                return run_script([sys.executable, "-B", str(SCRIPT.with_name(f"{script}.py")), *arguments],
                                      capture_output=True)

            def documents():
                return (json.loads(self.corpus), self.plan("a", "b"), {
                    "schema_version": 2, "source_kind": "model_observation", "configurations": [
                        self.results("a", lambda c, _: c["expected_verdict"]),
                        {"id": "b", "status": "not_evaluated", "reason": "no access"}]})

            places = [("corpus_id", lambda c, p, o: (c, "corpus_id")),
                      *((name, lambda c, p, o, name=name: (c["cases"][0], name))
                        for name in ("requirement", "path", "before", "after", "author_model")),
                      *((f"planned {name}", lambda c, p, o, name=name: (p["configurations"][0], name))
                        for name in ("id", "reviewer_model", "reviewer_effort")),
                      *((name, lambda c, p, o, name=name: (o["configurations"][0]["results"][0], name))
                        for name in ("reviewer_session_id", "observed_model", "observed_effort")),
                      ("reason", lambda c, p, o: (o["configurations"][1], "reason"))]
            error = b"factory_review_eval: Evaluation input is not valid UTF-8 JSON\n"
            for name, place in places:
                for surrogate in ("\ud800", "\udc00"):
                    corpus, plan, observations = documents()
                    target, key = place(corpus, plan, observations)
                    target[key] = f"{target[key]}{surrogate}"
                    with self.subTest(field=name, surrogate=ascii(surrogate)):
                        done = run("factory_review_eval", ["score", *scored], corpus, plan, observations)
                        self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", error))
            corpus, plan, observations = documents()
            corpus["corpus_id"] = "\ud800"
            with self.subTest("inputs"):
                done = run("factory_review_eval", ["inputs", *files], corpus, plan, observations)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", error))
            # factory_eval shares the decoder; it must not leave an empty report file behind.
            output = Path(directory) / "report.json"
            with self.subTest("factory_eval --output"):
                done = run("factory_eval", [*files, "--output", str(output)], {"corpus_id": "\ud800"}, plan,
                           observations)
                self.assertEqual((done.returncode, done.stdout, done.stderr, output.exists()),
                                 (2, b"", error.replace(b"factory_review_eval", b"factory_eval"), False))
            # json.dumps writes a character outside the BMP as a surrogate pair, which stays valid.
            corpus, plan, observations = documents()
            observations["configurations"][1]["reason"] = "\U0001F600"
            done = run("factory_review_eval", ["score", *scored], corpus, plan, observations)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["configurations"][1]["reason"], "\U0001F600")


if __name__ == "__main__":
    unittest.main()
