import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import operator_smoke, package_factory


ROOT = Path(__file__).resolve().parents[1]


class PackagedOperatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "local package"
        self.plugin = self.root / "plugins" / "factory"
        shutil.copytree(ROOT / "plugins/factory/factory", self.plugin / "factory",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for relative in package_factory.OPERATOR_PATHS:
            data = (ROOT / relative).read_bytes()
            for root, contents in ((self.root, data), (self.plugin, package_factory.installed_operator(data))):
                script = root / relative
                script.parent.mkdir(exist_ok=True)
                script.write_bytes(contents)

    def test_both_layouts_work_without_ambient_configuration_or_bytecode_writes(self):
        hostile = {
            "GIT_DIR": str(self.root / "foreign.git"), "GIT_CONFIG_COUNT": "invalid",
            "DOCKER_HOST": "invalid", "DARK_FACTORY_AGENT_RUNTIME": "invalid",
            "FACTORY_AGENT_RUNTIME": "invalid",
        }
        with patch.dict(os.environ, hostile):
            for root, installed in ((self.root, False), (self.plugin, True)):
                with self.subTest(installed=installed):
                    self.assertEqual(operator_smoke.check_operators(root, installed=installed), {
                        "location": "installed" if installed else "archive",
                        "doctor_missing_tools": True, "doctor_claude_stub": True,
                        "recipe_snapshot": True, "recipe_redaction": True,
                    })
        self.assertFalse((self.root / "foreign.git").exists())
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_doctor_requires_packaged_agents(self):
        (self.plugin / "factory" / "agents.py").unlink()
        for root, installed in ((self.root, False), (self.plugin, True)):
            with self.subTest(installed=installed):
                with self.assertRaisesRegex(ValueError, "doctor runtime probe"):
                    operator_smoke.check_operators(root, installed=installed)

    def test_missing_installed_modules_cannot_fall_back_to_checkout(self):
        # sources.py is also imported by the earlier doctor runtime probe.
        (self.plugin / "factory" / "preview.py").unlink()
        with self.assertRaisesRegex(ValueError, "recipe snapshot"):
            operator_smoke.check_operators(self.plugin, installed=True)

    def test_an_operator_that_writes_bytecode_fails_the_smoke_check(self):
        recipe = self.plugin / "scripts/factory_recipe_check.py"
        text = recipe.read_text(encoding="utf-8")
        recipe.write_text(text.replace("sys.dont_write_bytecode = True", "pass"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "plugin bytecode"):
            operator_smoke.check_operators(self.plugin, installed=True)

    def test_unsafe_diagnostics_are_rejected_without_echoing_subprocess_output(self):
        recipe = self.plugin / "scripts/factory_recipe_check.py"
        text = recipe.read_text(encoding="utf-8")
        recipe.write_text(text.replace('errors.append("invalid_recipe")',
                                       'errors.append("invalid_recipe")\n            print("DO_NOT_ECHO")'),
                          encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "recipe redaction") as error:
            operator_smoke.check_operators(self.plugin, installed=True)
        self.assertNotIn("DO_NOT_ECHO", str(error.exception))
        self.assertNotIn(str(self.plugin), str(error.exception))

    def test_wrong_status_stderr_or_unexpected_field_cannot_pass_doctor(self):
        path = self.root / "scripts/factory_doctor.py"
        original = path.read_text(encoding="utf-8")
        for old, new in (
            ("else 1\n", "else 0\n"),
            ("report = diagnose()", 'report = diagnose()\n    print("PRIVATE", file=sys.stderr)'),
            ("report = diagnose()", 'report = diagnose()\n    report["extra"] = "PRIVATE"'),
        ):
            with self.subTest(change=new):
                path.write_text(original.replace(old, new), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "doctor") as error:
                    operator_smoke.check_operators(self.root, installed=False)
                self.assertNotIn("PRIVATE", str(error.exception))

    def test_timeout_does_not_expose_arguments(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["PRIVATE"], 30)):
            with self.assertRaisesRegex(ValueError, "doctor") as error:
                operator_smoke.check_operators(self.root, installed=False)
        self.assertNotIn("PRIVATE", str(error.exception))
