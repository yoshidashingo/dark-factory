# ローカル検証契約

[`scripts/factory_verify.py`](../scripts/factory_verify.py) は手元と GitHub Actions で同じ検証コマンドを実行します。JSON report は各 check の `PASS`、`FAIL`、`SKIPPED`、終了コード、可能なら test 数と skip 理由を分けて記録します。SKIPPED は PASS として数えません。

## Python 3.12 と 3.14

```sh
python3.14 scripts/factory_verify.py
```

script は `python3.12`、`python3.14` を PATH から探し、起動後に各 interpreter が要求版を返すことを確認します。見つからない版は既定で `SKIPPED`、見つかった executable が別版を返す場合は `FAIL` です。各版について次を実行します。

- **static**: `plugins/factory`、`scripts`、`tests`、`formal` の Python source をその interpreter で `compile()` します。Pyc は生成しません。
- **acceptance**: `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory` と `-W error::ResourceWarning` を設定し、`python -m unittest discover -s tests -p 'test_*.py' -v` を実行します。test case の skip は理由と個数を acceptance 結果に残します。失敗や警告は `FAIL` です。

`--jobs N`（既定は1）で N を2以上にすると、各版の acceptance はテストファイルごとに別プロセスの `discover` を実行し、同時に N 個まで動かします。大きいファイルから始め、結果は1つの check にまとめます。どれかのファイルが失敗、異常終了、30分の時間切れになった場合、テストが1件も実行されなかった場合、ファイルごとまたは全体の実行件数が `discover` で数えた件数と合わない場合は `FAIL` です（class や module の setUp で skip した分は件数に含めて照合します）。中断すると子プロセスとその子孫を終了します。ただし、親が先に終了して切り離されたプロセスまでは追えません。また、`ps` が無い環境では、別のセッションを作った子孫は親が動いていても残ります。static、Lean、Docker の検査は直列のままです。ファイルごとにプロセスが分かれるため、あるファイルが残した状態が別のファイルに影響する不具合は見えません。直列と並列で結果が違うことがあります。

全 Python 版を必須にする場合は `--require-matrix` を付けます。欠けた版は `SKIPPED` から `FAIL` に変わります。

## Lean

`FACTORY_LEAN` があればそこに記録された実行ファイルを使い、なければ PATH の `lean` を探します。両方のケースで Lean 4.31.0 と同じ `bin` にある Lake の対を必須にします。Lean/Lake の未導入は既定では `SKIPPED`、`--require-lean` では `FAIL` です。明示された不正な `FACTORY_LEAN`、版不一致、対応 Lake 不在は常に `FAIL` です。install や network fetch は行いません。検証対象は `LeanOrderInvariantTests`、`LeanFormalProjectTests` の proof build/vector/mutant と `RecipeApprovalLeanTests` です。実行対象の skip は FAIL です。

## Docker

Docker 統合テストは既定で `SKIPPED` です。`--docker` を明示した場合に限り、Python 3.14 で preview、owner-label、factory end-to-end、business-rule comparator、business workflow の全6件を実行します。skip や6件未満の実行は FAIL です。local Docker Engine、local Unix socket、すでに存在する `python:3.12-slim` image が必要です。preview 実装は `--pull=never` を使い、image 不在や daemon 不在はその場で `FAIL` になります。image pull、Docker context の自動切替、remote preview、hosted runner への接続は行いません。

```sh
python3.14 scripts/factory_verify.py --docker
```

Docker を含む検査は、ローカル image があり、operator が Docker 実行を選んだ場合にだけ有効です。CI 用の必須ローカル契約は次のように呼びます。

```sh
FACTORY_LEAN=/path/to/lean-4.31.0/bin/lean \
  python3.14 scripts/factory_verify.py --require-matrix --require-lean
```

summary の `passed`、`failed`、`skipped` は check 単位です。acceptance 内で unittest が skip した個数・理由は該当 Python check の `test_count` と `skipped_test_reasons` に記録されます。Docker は明示 opt-in のままです。

## GitHub Actions

[`.github/workflows/tests.yml`](../.github/workflows/tests.yml) は、pull request と `main` への push で Python 3.12 の全テストを実行します（`main` では、マージ後の組み合わせを確かめます）。手動実行（workflow_dispatch）と `v*` タグでは `--require-matrix` を付けて 3.12 と 3.14 を実行します。workflow は Lean と Docker の検査を実行しないため、成功はリリース時の確認がそろったことを意味しません。
