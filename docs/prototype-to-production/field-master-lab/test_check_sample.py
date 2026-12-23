import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("check_sample.py")


class CheckerTests(unittest.TestCase):
    def run_check(self, directory):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), str(directory)],
                              capture_output=True, text=True, timeout=20)

    def test_candidate(self):
        result = self.run_check(SCRIPT.parent / "candidate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1600", result.stdout)

    def test_prototype_rejected(self):
        self.assertNotEqual(self.run_check(SCRIPT.parent / "prototype").returncode, 0)

    def test_mutation_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "logic.py").write_text(
                'def reconcile(current, observed):\n'
                '    current.clear()\n'
                '    return {"master": sorted(set(observed)), "review": []}\n')
            self.assertNotEqual(self.run_check(directory).returncode, 0)


if __name__ == "__main__":
    unittest.main()
