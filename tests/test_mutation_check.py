"""Tests for scripts/factory_mutation_check.py with a small synthetic application."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import preview

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "factory_mutation_check.py"

APP = '''from http.server import BaseHTTPRequestHandler, HTTPServer
PORT = 8765
LIMIT = 100


def decide(amount):
    return "allow" if amount <= LIMIT else "deny"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ready" if self.path == "/health" else decide(int(self.path.rsplit("=", 1)[1])).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
'''
# 0 passes, 10 is a failed assertion, and a crash of the check itself exits with 1.
CHECK = ("import sys,urllib.request as r; "
         "a=r.urlopen('http://127.0.0.1:8765/decide?amount='+sys.argv[1],timeout=20).read().decode(); "
         "assert a in ('allow','deny'); sys.exit(0 if a==sys.argv[2] else 10)")
BUILD = "compile(open('/workspace/app.py').read(),'app.py','exec')"
MUTATION = ("amount <= LIMIT", "amount < LIMIT")
SLOW = ("return \"allow\" if amount <= LIMIT", "return __import__(\"time\").sleep(30) if amount <= LIMIT")

# Stands in for the Docker CLI, as in tests/test_preview.py. It evaluates the
# mounted application, so each result follows from the exported version.
FAKE_DOCKER = r'''
import hashlib, json, os, pathlib, signal, subprocess, sys, time
state = pathlib.Path(__file__).resolve().parent
args = sys.argv[3:]
containers = state / "containers"
kind = args[0]
if kind == "exec":
    kind = "check" if "--workdir" in args else "health"
with (state / "log").open("a") as log:
    log.write(json.dumps([kind, *args[1:]]) + "\n")
def application(source):
    values = {"__name__": "app"}
    exec(compile((pathlib.Path(source) / "app.py").read_text(), "app.py", "exec"), values)
    return values
def container(key):
    for path in containers.iterdir():
        record = json.loads(path.read_text())
        if key in (record["name"], record["id"]):
            return path, record
    return None, None
if kind == "image":
    tag = (state / "image").read_text()
    print("{}" if "json" in args[-1] else args[2] if args[2].startswith("sha256:") else tag)
elif kind == "run":
    name = next(a for a in args if a.startswith("--name="))[7:]
    source = next(a for a in args if a.startswith("type=bind")).split("src=")[1].split(",")[0]
    record = {"name": name, "id": hashlib.sha256(name.encode()).hexdigest(), "source": source,
              "idle": "http.server" in args}
    (containers / name).write_text(json.dumps(record))
    if (state / "move-tag").exists():
        (state / "image").write_text("sha256:" + "b" * 64)
    print(record["id"])
elif kind == "health":
    record = container(args[1])[1]
    if not record["idle"] and application(record["source"])["PORT"] != int(args[6]):
        sys.exit(1)
    print(200)
elif kind == "check":
    record = container(args[3])[1]
    command = [a.replace("/workspace", record["source"]) for a in args[4:]]
    if "127.0.0.1:8765" not in command[3]:  # A random path can contain the digits.
        sys.exit(subprocess.run([sys.executable, *command[1:]], stderr=subprocess.DEVNULL).returncode)
    (state / "checking").touch()
    answer = application(record["source"])["decide"](int(command[4]))
    print("raw-log-text")
    sys.exit(0 if answer == command[5] else 10)
elif kind in ("stop", "rm"):
    if kind == "stop" and (state / "signal").exists():
        pid, position = json.loads((state / "signal").read_text())
        if sum(line.startswith('["stop"') for line in (state / "log").read_text().splitlines()) == position:
            os.kill(pid, signal.SIGTERM)
    path, _record = container(args[-1])
    if path is None:
        sys.exit(1)
    if kind == "rm" and not (state / "stuck").exists():
        path.unlink()
    print(args[-1])
elif kind == "ps":
    selector, wanted = args[args.index("--filter") + 1].split("=", 1)
    for path in containers.iterdir():
        record = json.loads(path.read_text())
        if selector == "id" and record["id"].startswith(wanted):
            print(record["id"], record["name"])
        elif selector == "name" and wanted in record["name"]:
            print(record["name"])
'''


def load():
    spec = importlib.util.spec_from_file_location("factory_mutation_check_for_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(amount, answer):
    return {"id": f"accept-{amount}", "category": "acceptance", "description": f"private wording {amount}",
            "argv": ["python3", "-I", "-c", CHECK, str(amount), answer], "timeout_seconds": 10}


STRONG = [check(99, "allow"), check(100, "allow"), check(101, "deny")]
WEAK = [STRONG[0], STRONG[2]]


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tool = load()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.email", "mutation@example.invalid")
        self.git("config", "user.name", "Mutation Tests")
        self.base = self.commit(APP)
        self.count = 0

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, source):
        (self.repo / "app.py").write_text(source, encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-q", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def spec(self, mutation=MUTATION, targets=("accept-100",), base=None, **changes):
        self.count += 1
        return {
            "schema_version": 1, "comparison_id": f"limit-{self.count}", "base_commit": base or self.base,
            "target": {"requirement": "order-limit", "condition": "amount-equals-limit", "check_ids": list(targets)},
            "mutation": {"path": "app.py", "before": mutation[0], "after": mutation[1]},
            "build": ["python3", "-I", "-c", BUILD],
            "witness": {"argv": ["python3", "-I", "-c", CHECK, "100", "allow"], "timeout_seconds": 10},
            **changes,
        }

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = self.tool.main([*map(str, args)])
        return code, stdout.getvalue(), stderr.getvalue()

    def pinned(self, spec, checks=STRONG):
        recipe = self.write(f"recipe-{spec['comparison_id']}.json", {
            "version": 1, "image": "python:3.12-slim", "argv": ["python3", "-I", "/workspace/app.py"],
            "port": 8765, "health_path": "/health", "checks": checks})
        code, stdout, stderr = self.cli(
            "pin", "--repo", self.repo, "--comparison", self.write("comparison.json", spec), "--recipe", recipe)
        self.assertEqual(code, 0, stderr)
        plan = self.root / f"plan-{spec['comparison_id']}.json"
        plan.write_text(stdout, encoding="utf-8")
        return plan, recipe

    def run_plans(self, *plans, code=0, options=()):
        arguments = [value for pair in plans for value in ("--plan", *pair)]
        actual, stdout, stderr = self.cli("run", "--repo", self.repo, *arguments, *options)
        self.assertEqual(actual, code, stdout + stderr)
        self.output = stdout
        return json.loads(stdout)

    def compare(self, spec, checks=STRONG, **options):
        report = self.run_plans(self.pinned(spec, checks), **options)
        self.assertEqual(sum(report["totals"].values()), 1)
        return report["comparisons"][0], report


class MutationCheckTests(Fixture):
    def setUp(self):
        super().setUp()
        self.docker = self.root / "docker-state"
        (self.docker / "containers").mkdir(parents=True)
        (self.docker / "image").write_text("sha256:" + "a" * 64)
        (self.docker / "containers" / "dark-factory-preview-foreign").write_text(
            json.dumps({"name": "dark-factory-preview-foreign", "id": "f" * 64}))
        script = self.docker / "docker"
        script.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}", encoding="utf-8")
        script.chmod(0o755)
        self.environment = dict(os.environ, PATH=f"{self.docker}{os.pathsep}{os.environ['PATH']}")
        patcher = patch("factory.preview._check_local_docker",
                        return_value=("local", "unix:///unused", self.environment))
        patcher.start()
        self.addCleanup(patcher.stop)

    def log(self, kind):
        path = self.docker / "log"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row[1:] for row in rows if row[0] == kind]

    def only_the_foreign_container_remains(self):
        self.assertEqual([p.name for p in (self.docker / "containers").iterdir()], ["dark-factory-preview-foreign"])

    def test_strong_checks_detect_the_changed_boundary(self):
        result, report = self.compare(self.spec())
        self.assertEqual((result["outcome"], result["reason"]), ("detected", "target_assertion_failed"))
        self.assertEqual([row["status"] for row in result["checks"]["base"]], ["passed"] * 3)
        self.assertEqual([(row["id"], row["status"], row["exit_code"]) for row in result["checks"]["mutant"]], [
            ("accept-99", "passed", 0), ("accept-100", "assertion_failed", 10), ("accept-101", "passed", 0)])
        self.assertEqual(result["failed_checks"], ["accept-100"])
        self.assertEqual(result["target"], {
            "requirement": "order-limit", "condition": "amount-equals-limit", "check_ids": ["accept-100"]})
        self.assertEqual(result["mutation"], {"path": "app.py", "line": 7})
        self.assertEqual(result["conditions"], {"recipe": "matched", "versions": "matched", "image": "matched"})
        self.assertEqual(report["totals"], {"detected": 1, "missed": 0, "inconclusive": 0})
        self.assertEqual(report["kind"], "mutation_comparison_result")
        self.assertIs(report["affects_gates"], False)

    def test_weak_checks_miss_the_same_violation_although_all_pass(self):
        result, report = self.compare(self.spec(targets=()), WEAK)
        self.assertEqual({row["status"] for row in result["checks"]["mutant"]}, {"passed"})
        self.assertEqual((result["outcome"], result["reason"]), ("missed", "no_check_for_condition"))
        self.assertEqual(report["totals"], {"detected": 0, "missed": 1, "inconclusive": 0})
        # A check that claims the condition but does not test it is a miss as well.
        result, _report = self.compare(self.spec(targets=("accept-99",)), WEAK)
        self.assertEqual((result["outcome"], result["reason"]), ("missed", "target_checks_passed"))

    def test_another_failed_assertion_is_not_a_detection_and_is_named(self):
        result, report = self.compare(self.spec(targets=("accept-101",)))
        self.assertEqual((result["outcome"], result["reason"]), ("missed", "only_other_assertions_failed"))
        self.assertEqual(result["failed_checks"], ["accept-100"])
        self.assertEqual(report["totals"]["detected"], 0)

    def test_a_changed_recipe_or_image_stops_before_any_container(self):
        plan, recipe = self.pinned(self.spec())
        original = recipe.read_text(encoding="utf-8")
        changed = json.loads(original)
        changed["checks"][1]["timeout_seconds"] = 11
        recipe.write_text(json.dumps(changed), encoding="utf-8")
        result = self.run_plans((plan, recipe), code=1)["comparisons"][0]
        self.assertEqual((result["outcome"], result["reason"]), ("inconclusive", "recipe_changed"))
        self.assertEqual(result["conditions"], {"recipe": "changed", "versions": "not_checked", "image": "not_checked"})
        recipe.unlink()
        self.assertEqual(self.run_plans((plan, recipe), code=1)["comparisons"][0]["reason"], "recipe_unavailable")

        recipe.write_text(original, encoding="utf-8")
        edited = json.loads(plan.read_text())
        edited["spec"]["mutation"]["after"] = "amount > LIMIT"
        other = self.write("edited.json", edited)
        self.assertEqual(self.run_plans((other, recipe), code=1)["comparisons"][0]["reason"], "versions_changed")

        (self.docker / "image").write_text("sha256:" + "b" * 64)
        report = self.run_plans((plan, recipe), code=1)
        self.assertEqual(report["comparisons"][0]["reason"], "image_changed")
        self.assertEqual(report["totals"], {"detected": 0, "missed": 0, "inconclusive": 1})
        self.assertEqual(self.log("run"), [])

    def test_each_broken_comparison_is_inconclusive_with_its_reason(self):
        cases = {
            "base check fails": (self.spec(), [dict(STRONG[0], argv=[*STRONG[0]["argv"][:-1], "deny"]), *STRONG[1:]],
                                 "base", "checks", "base_check_failed"),
            "build fails": (self.spec((MUTATION[0], "amount <")), STRONG, "mutant", "build", "build_failed"),
            "start fails": (self.spec(("PORT = 8765", "PORT = 9999")), STRONG, "mutant", "witness", "start_failed"),
            "witness times out": (self.spec(SLOW, witness={
                "argv": ["python3", "-I", "-c", CHECK, "99", "allow"], "timeout_seconds": 3}), STRONG,
                "mutant", "witness", "check_timed_out"),
            "check crashes": (self.spec((MUTATION[0], "undefined_name")), STRONG, "mutant", "witness", "check_error"),
            "build times out": (self.spec(build=["python3", "-I", "-c", (
                "import time; time.sleep(30 if 'amount < LIMIT' in open('/workspace/app.py').read() else 0)")]),
                STRONG, "mutant", "build", "check_timed_out"),
            # This witness fails on both versions, so it does not show the mutation.
            "witness fails on the base": (self.spec(witness={
                "argv": ["python3", "-I", "-c", CHECK, "99", "deny"], "timeout_seconds": 10}), STRONG,
                "base", "witness", "mutation_not_shown"),
            "nothing changes": (self.spec((MUTATION[0], "amount < LIMIT + 1")), STRONG,
                                "mutant", "witness", "mutation_not_shown"),
        }
        with patch("factory.preview.HEALTH_TIMEOUT", 1.0), patch("factory.preview.DEFAULT_CHECK_TIMEOUT", 3.0):
            for name, (spec, checks, version, step, reason) in cases.items():
                with self.subTest(name):
                    result, report = self.compare(spec, checks, code=1)
                    self.assertEqual((result["outcome"], result["reason"]), ("inconclusive", reason))
                    self.assertEqual(result["stopped_at"], {"version": version, "step": step})
                    self.assertEqual(report["totals"], {"detected": 0, "missed": 0, "inconclusive": 1})
                    self.only_the_foreign_container_remains()
                    if name == "base check fails":
                        self.assertEqual(result["failed_checks"], ["accept-99"])

    def test_a_tag_that_moves_during_the_run_does_not_change_the_image(self):
        plan = self.pinned(self.spec())
        (self.docker / "move-tag").touch()
        self.assertEqual(self.run_plans(plan)["comparisons"][0]["outcome"], "detected")
        self.assertEqual((self.docker / "image").read_text(), "sha256:" + "b" * 64)
        used = [value for row in self.log("run") for value in row if value.startswith("sha256:")]
        self.assertEqual(used, ["sha256:" + "a" * 64] * 6)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_a_signal_during_the_last_cleanup_keeps_the_results_and_the_exit_code(self):
        first, second = self.pinned(self.spec()), self.pinned(self.spec())
        (self.docker / "signal").write_text(json.dumps([os.getpid(), 6]))
        report = self.run_plans(first, code=143)
        self.assertEqual(report["totals"], {"detected": 1, "missed": 0, "inconclusive": 0})
        self.assertEqual(report["not_run"], [])
        (self.docker / "log").unlink()
        report = self.run_plans(first, second, code=143)
        self.assertEqual([item["reason"] for item in report["comparisons"]], ["target_assertion_failed", "interrupted"])
        self.assertEqual(len(self.log("run")), 6)
        self.only_the_foreign_container_remains()

    def test_a_timed_out_or_crashed_check_outweighs_a_failed_target(self):
        for after, status in (
            ('return __import__("time").sleep(30) if amount == 99 else "allow" if amount < LIMIT', "timed_out"),
            ('return {}[amount] if amount == 99 else "allow" if amount < LIMIT', "error"),
        ):
            with self.subTest(status):
                checks = [dict(item, timeout_seconds=3 if item["id"] == "accept-99" else 10) for item in STRONG]
                result, report = self.compare(self.spec((SLOW[0], after)), checks, code=1)
                self.assertEqual([row["status"] for row in result["checks"]["mutant"]],
                                 [status, "assertion_failed", "passed"])
                self.assertEqual(result["reason"], f"check_{status}")
                # Only a timed-out check makes the preview replace its container.
                self.assertEqual(len(self.log("run")), 7 if status == "timed_out" else 6)
                (self.docker / "log").unlink()
                self.assertEqual(result["stopped_at"], {"version": "mutant", "step": "checks"})
                self.assertEqual(report["totals"], {"detected": 0, "missed": 0, "inconclusive": 1})

    def test_the_time_limit_stops_the_comparison_and_removes_its_container(self):
        spec = self.spec(SLOW, witness={"argv": ["python3", "-I", "-c", CHECK, "99", "allow"], "timeout_seconds": 100})
        plan = self.pinned(spec)
        begin = time.monotonic()
        result = self.run_plans(plan, code=1, options=("--max-seconds", 4))["comparisons"][0]
        self.assertLess(time.monotonic() - begin, 20)
        self.assertEqual((result["outcome"], result["reason"]), ("inconclusive", "time_limit"))
        self.only_the_foreign_container_remains()

    def test_no_snapshot_is_exported_after_the_time_limit(self):
        plans = [self.pinned(self.spec()) for _ in range(3)]
        export, step = self.tool.branch.export_revision_snapshot, self.tool._run_step

        def expire(function):
            def wrapped(*args):
                try:
                    return function(*args)
                finally:
                    self.tool.STOP_REQUESTED.get().set()
            return wrapped

        # The limit passes in the first container, or during the first of two exports.
        for name, function, exports in (("_run_step", expire(step), 2), ("export", expire(export), 1)):
            with self.subTest(name), patch.object(
                self.tool.branch, "export_revision_snapshot", side_effect=function if name == "export" else export
            ) as exported, patch.object(self.tool, "_run_step", function if name == "_run_step" else step):
                report = self.run_plans(*plans, code=1)
                self.assertEqual(exported.call_count, exports)
                self.assertEqual([(row["outcome"], row["reason"]) for row in report["comparisons"]],
                                 [("inconclusive", "time_limit")] * 3)
                self.assertEqual(report["totals"], {"detected": 0, "missed": 0, "inconclusive": 3})
                self.assertEqual(report["not_run"], [])
                for row in report["comparisons"][1:]:
                    self.assertEqual(row["stopped_at"], {"version": None, "step": "conditions"})
                    self.assertEqual(set(row["conditions"].values()), {"not_checked"})
                self.only_the_foreign_container_remains()

    def test_an_unremoved_container_is_named_and_makes_the_result_inconclusive(self):
        plan = self.pinned(self.spec())
        (self.docker / "stuck").touch()
        result = self.run_plans(plan, code=1)["comparisons"][0]
        self.assertEqual((result["outcome"], result["reason"]), ("inconclusive", "cleanup_unconfirmed"))
        self.assertTrue((self.docker / "containers" / result["leftover_container"]).exists())

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_an_interruption_is_reported_and_cleans_up_only_this_trial(self):
        spec = self.spec(SLOW, witness={"argv": ["python3", "-I", "-c", CHECK, "99", "allow"], "timeout_seconds": 100})
        slow, second = self.pinned(spec), self.pinned(self.spec())
        code = (
            "import json, runpy, sys\nfrom unittest.mock import patch\n"
            "environment = json.loads(sys.argv[1])\nsys.argv = sys.argv[2:]\n"
            "with patch('factory.preview._check_local_docker', return_value=('local', 'unix:///unused', environment)):\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(number=number):
                temporary = self.root / f"tmp-{number}"
                temporary.mkdir()
                (self.docker / "log").unlink(missing_ok=True)
                process = subprocess.Popen(
                    [sys.executable, "-c", code, json.dumps(self.environment), str(SCRIPT), "run",
                     "--repo", str(self.repo), "--plan", *map(str, slow), "--plan", *map(str, second)],
                    env=dict(os.environ, PYTHONPATH=str(Path(preview.__file__).parents[1]), TMPDIR=str(temporary)),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.addCleanup(process.kill)
                deadline = time.monotonic() + 40
                # Base: build, witness, three checks. Mutant: build, then the slow witness.
                while time.monotonic() < deadline and len(self.log("check")) < 7:
                    time.sleep(0.05)
                process.send_signal(number)
                stdout, stderr = process.communicate(timeout=40)
                self.assertEqual(process.returncode, 128 + number, stderr)
                report = json.loads(stdout)
                self.assertEqual(report["comparisons"][0]["reason"], "interrupted")
                self.assertEqual(report["comparisons"][0]["stopped_at"], {"version": "mutant", "step": "witness"})
                self.assertEqual(report["totals"], {"detected": 0, "missed": 0, "inconclusive": 1})
                self.assertEqual(report["not_run"], ["limit-2"])
                self.assertEqual(list(temporary.iterdir()), [])
                self.only_the_foreign_container_remains()

    def test_repository_and_receipts_stay_unchanged_and_reruns_start_fresh(self):
        self.git("branch", "factory/" + "1" * 32)
        receipt = self.repo / ".git" / "dark-factory" / "runs" / "receipt.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text('{"passed": true}', encoding="utf-8")
        (self.repo / "app.py").write_text("uncommitted work\n", encoding="utf-8")
        plan = self.pinned(self.spec())

        def state():
            files = [*self.repo.rglob("*"), *plan]
            return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}

        before = state()
        first = self.run_plans(plan)
        runs = self.log("run")
        second = self.run_plans(plan)
        self.assertEqual(state(), before)
        self.assertEqual(first, second)
        self.only_the_foreign_container_remains()

        # Build, witness and checks each start from a new container for both versions.
        def pick(rows, prefix):
            return [next(value for value in row if value.startswith(prefix)) for row in rows]

        self.assertEqual(len(runs), 6)
        everything = self.log("run")
        self.assertEqual(len(set(pick(everything, "--name="))), 12)
        self.assertEqual(len(set(pick(runs, "dark-factory.run_id="))), 1)
        self.assertEqual(len(set(pick(everything, "dark-factory.run_id="))), 2)
        sources = pick(runs, "type=bind")
        self.assertEqual((len(set(sources[:3])), len(set(sources[3:])), len(set(sources))), (1, 1, 2))
        self.assertFalse(set(sources) & set(pick(everything[6:], "type=bind")))
        for source in sources:
            self.assertNotRegex(source, "mutant|mutation|base")
            self.assertFalse(Path(source.split("src=")[1].split(",")[0]).exists())

        # Apart from its identity and version, both sides get the same container and commands.
        def same(row):
            return [value for value in row if not value.startswith(("--name=", "type=bind"))]

        self.assertEqual([same(row) for row in runs[:3]], [same(row) for row in runs[3:]])
        self.assertIn("sha256:" + "a" * 64, runs[0])
        commands = [row[3:] for row in self.log("check")[:10]]
        self.assertEqual(commands[:5], commands[5:])

    def test_output_has_no_commands_descriptions_code_or_raw_logs(self):
        self.compare(self.spec())
        for private in ("raw-log-text", "private wording", "urllib", "LIMIT", str(self.root)):
            self.assertNotIn(private, self.output)

    def test_totals_count_each_outcome_separately(self):
        broken = self.spec((MUTATION[0], "amount <"))
        report = self.run_plans(
            self.pinned(broken), self.pinned(self.spec()), self.pinned(self.spec(targets=()), WEAK), code=1)
        self.assertEqual([item["outcome"] for item in report["comparisons"]], ["inconclusive", "detected", "missed"])
        self.assertEqual(report["totals"], {"detected": 1, "missed": 1, "inconclusive": 1})

    def test_invalid_comparisons_and_plans_are_rejected_before_any_run(self):
        plan, recipe = self.pinned(self.spec())
        document = json.loads(plan.read_text())
        specs = {
            "unknown field": {**self.spec(), "note": "x"},
            "short commit": self.spec(base=self.base[:12]),
            "missing commit": self.spec(base="0" * 40),
            "no change": self.spec((MUTATION[0], MUTATION[0])),
            "absent text": self.spec(("no such text", "x")),
            "two places": self.spec(("LIMIT", "OTHER")),
            "overlapping places": self.spec(("  ", " ")),
            "surrogate": self.spec(("\ud800", "x")),
            "outside": self.spec(),
            "unknown target": self.spec(targets=("accept-1",)),
            "bad build": self.spec(build=[]),
            "bad witness": self.spec(witness={"argv": ["python3"], "timeout_seconds": 0}),
        }
        specs["outside"]["mutation"]["path"] = "../app.py"
        for name, spec in specs.items():
            with self.subTest(name):
                code, stdout, stderr = self.cli("pin", "--repo", self.repo, "--recipe", recipe,
                                                "--comparison", self.write("comparison.json", spec))
                self.assertEqual((code, stdout), (2, ""))
                self.assertNotIn(str(self.root), stderr)
        plans = {}
        for name, field, value in (("kind", "kind", "preview"), ("image", "image_id", "python:3.12-slim"),
                                   ("digest", "recipe_sha256", "x"), ("version", "schema_version", 2)):
            plans[name] = {**copy.deepcopy(document), field: value}
        unreadable = self.root / "unreadable.json"
        comparison = self.write("comparison.json", self.spec())
        # Python 3.14 decodes tens of thousands of levels, depending on the stack size.
        # The recipe text stays below the recipe size limit, so its content is what is refused.
        number = '{"version": ' + "1" * 5_000 + "}"
        for text, recipe_text, message in (
            ("[" * 1_000_000 + "]" * 1_000_000, "[" * 30_000 + "]" * 30_000, "The input JSON is nested too deeply"),
            (number, number, "Evaluation input is not valid UTF-8 JSON"),
        ):
            unreadable.write_text(text, encoding="utf-8")
            unreadable_recipe = self.root / "unreadable-recipe.json"
            unreadable_recipe.write_text(recipe_text, encoding="utf-8")
            for arguments, expected in (
                (("pin", "--comparison", unreadable, "--recipe", recipe), message),
                (("run", "--plan", unreadable, recipe), message),
                (("pin", "--comparison", comparison, "--recipe", unreadable_recipe),
                 "The recipe is not usable; see factory_recipe_check.py"),
            ):
                with self.subTest(message=message, action=arguments[:2]):
                    self.assertEqual(self.cli(*arguments, "--repo", self.repo),
                                     (2, "", f"factory_mutation_check: {expected}\n"))
            result = self.run_plans((plan, unreadable_recipe), code=1)["comparisons"][0]
            self.assertEqual(result["reason"], "recipe_unavailable")
        for name, value in plans.items():
            with self.subTest(name):
                code, stdout, _stderr = self.cli(
                    "run", "--repo", self.repo, "--plan", plan, recipe, "--plan", self.write("bad.json", value), recipe)
                self.assertEqual((code, stdout), (2, ""))
        for arguments in (("--plan", plan, recipe, "--plan", plan, recipe),
                          ("--plan", plan, recipe, "--max-seconds", 0),
                          ("--plan", plan, recipe) * 21):
            self.assertEqual(self.cli("run", "--repo", self.repo, *arguments)[0], 2)
        self.assertEqual(self.log("run"), [])


@unittest.skipUnless(os.environ.get("FACTORY_TEST_DOCKER") == "1",
                     "set FACTORY_TEST_DOCKER=1 for the local Docker mutation comparison")
class DockerMutationCheckTests(Fixture):
    def test_real_preview_separates_detected_missed_and_inconclusive(self):
        with patch("factory.preview.HEALTH_TIMEOUT", 8.0):
            report = self.run_plans(
                self.pinned(self.spec()),
                self.pinned(self.spec(targets=()), WEAK),
                self.pinned(self.spec(targets=("accept-101",))),
                self.pinned(self.spec((MUTATION[0], "amount <"))),
                self.pinned(self.spec(("PORT = 8765", "PORT = 9999"))),
                self.pinned(self.spec((MUTATION[0], "undefined_name"))),
                self.pinned(self.spec(SLOW, witness={
                    "argv": ["python3", "-I", "-c", CHECK, "99", "allow"], "timeout_seconds": 3})),
                code=1,
            )
        rows = report["comparisons"]
        self.assertEqual([(row["outcome"], row["reason"]) for row in rows], [
            ("detected", "target_assertion_failed"), ("missed", "no_check_for_condition"),
            ("missed", "only_other_assertions_failed"), ("inconclusive", "build_failed"),
            ("inconclusive", "start_failed"), ("inconclusive", "check_error"), ("inconclusive", "check_timed_out")])
        self.assertEqual(rows[0]["failed_checks"], ["accept-100"])
        self.assertEqual(report["totals"], {"detected": 1, "missed": 2, "inconclusive": 4})
        self.assertRegex(rows[0]["image_id"], r"\Asha256:[0-9a-f]{64}\Z")
        self.assertEqual([row["leftover_container"] for row in rows], [None] * 7)


if __name__ == "__main__":
    unittest.main()
