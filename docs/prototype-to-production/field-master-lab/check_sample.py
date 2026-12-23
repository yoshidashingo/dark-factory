"""Check a directory containing logic.py against the sample contract."""
import importlib.util
from itertools import product
from pathlib import Path
import sys

sys.dont_write_bytecode = True

BUDGET, REGION, BID = "1日の予算", "配信地域", "入札戦略"
CASES = [
    ([BUDGET, REGION], [REGION, BID, BID],
     {"master": [BUDGET, BID, REGION], "review": [BUDGET]}),
    ([BUDGET, REGION], [],
     {"master": [BUDGET, REGION], "review": [BUDGET, REGION]}),
    ([], [BID, BID], {"master": [BID], "review": []}),
]


def check(reconcile):
    def verify(current, observed, expected):
        old, new = current[:], observed[:]
        result = reconcile(current, observed)
        if result != expected or current != old or observed != new:
            raise AssertionError(f"{old=}, {new=}, {result=}, {expected=}")
        again = reconcile(result["master"][:], new[:])
        if again != expected:
            raise AssertionError(f"再実行の結果が不一致 {again=}, {expected=}")
        return result

    for current, observed, expected in CASES:
        result = verify(current[:], observed[:], expected)
        print(f"現行 {current} 取得 {observed} 期待 {expected} 結果 {result}")
    ids = [BUDGET, REGION, BID]
    lists = [list(items) for n in range(4) for items in product(ids, repeat=n)]
    for current, observed in product(lists, repeat=2):
        expected = {"master": sorted(set(current) | set(observed)),
                    "review": sorted(set(current) - set(observed))}
        verify(current[:], observed[:], expected)
    print(f"全 {len(lists) ** 2} 組を確認")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("使い方 python3 -B check_sample.py candidate")
    path = Path(sys.argv[1]) / "logic.py"
    spec = importlib.util.spec_from_file_location("sample_logic", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"読み込めません {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    check(module.reconcile)


if __name__ == "__main__":
    main()
