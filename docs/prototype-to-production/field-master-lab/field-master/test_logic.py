"""Baseline happy paths; list return assertions will change with the proposal."""
import unittest

from logic import reconcile


class ReconcileTests(unittest.TestCase):
    def test_addition(self):
        self.assertEqual(
            reconcile(["item-a"], ["item-b", "item-a"]),
            ["item-a", "item-b"],
        )

    def test_duplicate_removal(self):
        self.assertEqual(
            reconcile(["item-a"], ["item-a", "item-a"]), ["item-a"]
        )


if __name__ == "__main__":
    unittest.main()
