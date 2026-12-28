# ローカル検証契約

[`scripts/factory_verify.py`](../scripts/factory_verify.py) は外部の hosted CI 設定を変更せず、同じローカル検証コマンドを再現します。JSON report は各 check の `PASS`、`FAIL`、`SKIPPED`、終了コード、可能なら test 数と skip 理由を分けて記録します。SKIPPED は PASS として数えません。

## Python 3.11–3.14

```sh
python3.14 scripts/factory_verify.py
```

script は `python3.11`、`python3.12`、`python3.13`、`python3.14` を PATH から探し、起動後に各 interpreter が要求版を返すことを確認します。見つからない版は既定で `SKIPPED`、見つかった executable が別版を返す場合は `FAIL` です。各版について次を実行します。

- **static**: `plugins/factory`、`scripts`、`tests`、`formal` の Python source をその interpreter で `compile()` します。Pyc は生成しません。
- **acceptance**: `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory` と `-W error::ResourceWarning` を設定し、`python -m unittest discover -s tests -p 'test_*.py' -v` を実行します。test case の skip は理由と個数を acceptance 結果に残します。失敗や警告は `FAIL` です。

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

summary の `passed`、`failed`、`skipped` は check 単位です。acceptance 内で unittest が skip した個数・理由は該当 Python check の `test_count` と `skipped_test_reasons` に記録されます。Docker は明示 opt-in のままです。これは再現可能なローカル実行契約であり、GitHub Actions 等の workflow が導入・検証されたことを意味しません。

## 保存形式・判定規則・承認条件を変更する前の設計メモ

このいずれかを変える場合は、実装前に以下を設計メモに記入し、PR に参照先と確認結果を残します。旧承認のまま本来止めるべき工程に進める場合は、設計審査で止めます。

| 項目 | 決めること | 記入例（#142 の変更リスク判定） |
| --- | --- | --- |
| 保存・読込 | 書き出す版、読み取れる版、意味が変わるデータ | 現行の版3で保存し、版1・2の run も読み取る。依存先の拡大で以前の判定が変わり得る。 |
| 再開・承認 | 候補・レシピ・審査結果との対応、審査の独立性、再利用と失効の条件、停止位置 | 通常の旧 low は承認不要。旧 medium・high は無効。旧 high に独立レビュー2件と人の承認があっても再承認できず、preview の前で止まる。現行 high は候補とレシピに対応する独立レビュー2件と復旧計画を伴う承認を確認する。 |
| 復旧 | 更新前の控え、旧版へ戻せない条件、再判定手順 | 更新前の run と対応する実行環境を保全する。版3を読めない旧版に新しい記録を渡さない。失効した判定は新しい run でやり直す。 |
| 正常例・反例 | 読込と再開を分けて確かめる試験名 | `test_resumed_run_with_legacy_risk_reports` で旧 low と旧 medium・high を比較し、`test_high_risk_requires_two_independent_reviews_and_explicit_plan` で現行 high を確認する。 |

## 同じ原因の反例と対照

指摘を受けたら、失敗入力と条件だけを外した対照を対にし、同じ原因の例をまとめて確認します。#141 では、条件付きの除外で指定ファイルを隠さず、無条件なら除外します。`tests/test_issue_scope_workflow.py` の表で改行、箇条書き、日本語の括弧を比較し、工程試験は代表例に絞ります。通常枠の8件は受け渡せます。9件は `issue_scope_incomplete` で止まり、対象9件・省略1件、要件のモデル呼び出し0件、保存した診断と表示の一致を確かめます。必須内容の UTF-8 JSON は256,000バイトちょうどと1バイト超過を比較します。

再審査には元の指摘、同じ原因の反例、対照、修正前後の結果と対象 SHA をまとめます。未実施なら理由を記載します。独立レビュアーは修正差分と波及範囲を確認し、前提が変われば設計まで戻ります。

## ローカルで関連試験の候補を確認する

対象リポジトリの信頼済みチェックアウトのルートで、比較元と比較先の完全なコミット SHA を `BASE_SHA` と `HEAD_SHA` に設定して実行します。未審査の変更を含む比較先に切り替える必要はありません。

```sh
python3 -I scripts/plan_related_tests.py --base "$BASE_SHA" --head "$HEAD_SHA"
```

比較元の `scripts/plan_related_tests.py` 内の対応表と、変更された試験自身から候補を選びます。対応表がない過去のコミットを比較元にすると全体検証が必要です。比較元に一致するレビュー済みグラフがある場合は、末尾に `--graph-run ID` を付け、`ID` をその run の識別子に置き換えると、逆依存から候補を追加できます。グラフで既存の候補を減らすことはありません。

JSON の `candidates` と選択理由 `reasons` に加え、必ず `full_required` と `unresolved` を確認します。候補があっても `full_required` が `true` なら全体検証が必要です。`executed: false` は試験が未実行であることを示します。JSON を直接コマンドとして実行せず、将来の選択実行は別工程で信頼済みの対応表にある試験だけに限定します。候補の有無にかかわらず、AGENTS.md の全体検証の条件、Lean の必須条件、Docker の明示指定を維持します。

## 関連試験の候補を評価する最初の2週間

dark-factory 自体の開発で候補一覧の利用を始めた日から2週間、既存の全体検証を維持します。各 PR で同じ SHA・同じ環境の全体検証の失敗一覧と候補を照合し、候補外の変更起因の失敗を記録します。候補を実行した結果や、アプリの acceptance 検査の充足・承認として扱いません。

計画だけの期間は関連試験の実行時間を「未計測」とします。選択実行を試す段階では、全体検証だけが検出した変更起因の失敗、両方の実測時間、同じ原因で再指摘された回数、設計後に発覚した承認漏れを PR ごとに記録します。比較できない項目は未計測とし、PR の経過時間から工数を推定しません。見逃しがあればその分類の絞り込みを止め、対応表と反例を修正します。
