import unittest

from logic import reconcile


class ReconcileTests(unittest.TestCase):
    def test_sample(self):
        current = ["1日の予算", "配信地域"]
        observed = ["配信地域", "入札戦略", "入札戦略"]
        self.assertEqual(reconcile(current, observed), {
            "master": ["1日の予算", "入札戦略", "配信地域"],
            "review": ["1日の予算"],
        })

    def test_empty_observations(self):
        current = ["1日の予算", "配信地域"]
        self.assertEqual(reconcile(current, []), {
            "master": current, "review": current,
        })

    def test_replay(self):
        current, observed = [], ["入札戦略", "入札戦略"]
        first = reconcile(current, observed)
        self.assertEqual(first, {"master": ["入札戦略"], "review": []})
        self.assertEqual(reconcile(first["master"], observed), first)
        self.assertEqual(current, [])
        self.assertEqual(observed, ["入札戦略", "入札戦略"])


if __name__ == "__main__":
    unittest.main()
