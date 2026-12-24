# 受け入れの根拠

検査が合格したことと、要件の各条件を確かめたことは別です。この文書では、条件ごとの確認状況と、実装前に決めた期待値の扱いを説明します。

## 条件ごとの確認状況（#110）

受け入れ検査の公開契約 `acceptance_contract` に `conditions` を書くと、その検査で確かめる条件を一つずつ宣言できます。`conditions` は任意です。書かないrecipeの正規化結果、digest、合否は従来と同じです。

```json
"acceptance_contract": {
  "path": "records.py",
  "expected_format": "Python module",
  "properties": ["records"],
  "conditions": [
    {
      "id": "record-kept",
      "given": "One stored record and a caller without permission.",
      "when": "The caller deletes the record.",
      "observe": "The record store",
      "then": "The record still exists."
    }
  ]
}
```

条件の文章は公開契約です。モデルへの入力とレポートに入るので、非公開の入力値やコマンドを書かないでください。条件は一つの検査に16件、recipe全体で40件までです。

`spec` では、各受け入れ基準がどの条件に対応するかを仕様に書き、独立レビューで確認します。検査は、観測した条件だけを標準出力に一行ずつ報告します。

```text
factory-condition:record-kept:match
factory-condition:record-kept:mismatch
```

Factoryが読むのは、宣言済みの条件IDと `match` / `mismatch` だけで構成された行です。それ以外の出力は捨てます。検査の出力から条件を追加したり、文章を公開したりはできません。

`factory status` の `condition_evidence` とレポートに、条件ごとの状態、件数、要件、基準、検査の合否を表示します。`status` では検証レビューの判定も並べて表示します。検証がBLOCKになった場合も表示されます。

| 状態 | 意味 |
|---|---|
| `confirmed` | 承認した候補の検証で `match` を観測した |
| `mismatch` | 同じ検証で `mismatch` を観測した |
| `unverified` | 根拠がない。`reason` に理由を示す |

| `reason` | 意味 |
|---|---|
| `no_declared_condition` | 基準に対応する条件が宣言されていない（以前のrunを含む） |
| `no_approved_criterion` | 条件に対応する基準が仕様にない |
| `recipe_not_configured` | recipeなしで仕様を承認した |
| `check_not_run` / `check_incomplete` | 検査が未実行、または時間切れ |
| `not_observed` | 検査はその条件を報告しなかった |
| `conflicting_observation` | 同じ条件に `match` と `mismatch` の両方が出た |
| `output_unusable` | 出力が長すぎるか、読み取れない |
| `condition_version_mismatch` / `run_mismatch` / `candidate_version_mismatch` / `recipe_version_mismatch` | 条件、run、候補、recipeの版が合わない |

この表示は合否を変えません。検査が合格していても `mismatch` や `unverified` は表示され、検査の失敗と独立レビューのBLOCKは従来どおり効きます。`mismatch` で止めたい場合は、検査を0以外の終了コードで終わらせてください。

検査の報告が正しいかどうかは、検査の作り方に依存します。候補の出力を検査の標準出力へそのまま流すと、候補が報告行を偽れます。候補の出力は検査の中で受け取り、判定だけを出力してください。

## 実装前に決めた期待値（#111）

[外部シナリオ](delivery.md)の検査に `independent_expectation` を付けると、「期待値を実装前に決め、候補の応答とは別の経路で結果を確かめる」ことをその検査に要求できます。付けない検査とシナリオは従来どおり動き、独立確認は `unverified` と表示します。

```json
{
  "id": "cancel-order",
  "category": "acceptance",
  "description": "Cancel an unshipped order.",
  "file": "cancel.py",
  "argv": ["python3", "-I", "/factory-holdout/cancel.py"],
  "independent_expectation": {
    "specification_version": "orders-1",
    "requirement_id": "REQ-001",
    "basis_reference": "Order rules, section 3",
    "observation_method": "Read the order store directly after the call.",
    "expected": {"response": "accepted", "independent": "cancelled"}
  }
}
```

`response` は候補の応答、`independent` は検証側が別の経路で読んだ結果です。検査は期待値を持たず、観測した値だけを標準出力の一行で報告します。

```text
factory-observed:{"response":"accepted","independent":"cancelled"}
```

Factoryが期待値と比べ、`match`、`mismatch`、`unavailable` だけを保存します。別経路の値を読めなかったときは `independent` を書かないでください。応答の値では補いません。報告行がない、二つ以上ある、形式が違う場合も `unavailable` です。

手順は次のとおりです。

1. `requirements` の後で要件IDを確かめ、シナリオを用意します。
2. `--holdout-scenario` を付けて `spec` を通します。仕様がシナリオのdigestを固定します。
3. 期待値を確認した本人が、自分の端末で承認します。根拠、観測方法、期待値の全文と一度限りのコードが端末に表示されます。

   ```sh
   factory expectations approve --repo "$APP" --run RUN_ID --holdout-scenario /private/scenario.json
   ```

4. `implement` 以降へ進みます。承認がない間、`implement` は試行を始めずに止まります。

承認は、そのrunの実装の試行が0回のときだけ保存できます。順序はFactoryの記録で決まり、入力に書いた時刻は使いません。対象仕様の版、根拠の参照先、期待値、観測方法、検査の内容のどれを変えてもシナリオのdigestが変わり、以前の承認では進めません。新しいrunを作って承認し直してください。

同じ候補が、承認より前に別のrunで実装されていた場合も `confirmed` にしません（`candidate_predates_expectation`）。以前のrunが同じ期待値を実装前に承認していた場合は除きます。

`preview`、`verify`、`serve`、レシートの作成は、すべての対象検査が `confirmed` でなければ通りません。結果は `factory status` の `independent_expectations` で確認できます。`insufficient` は根拠不足、`mismatch` は不一致で、`response` と `independent` のどちらが合わなかったかも分かります。レシートには検査ID、要件ID、digest、状態だけを載せ、レポートには件数だけを載せます。期待値、根拠、観測方法、観測した値は、モデル、レポート、レシート、エラーに出しません。

### 限界

- `confirmed` は、期待値を先に決めたことと、観測が一致したことだけを示します。期待値が正しいか、根拠から正しく導いたかは、承認する人が確かめる必要があります。
- 観測が本当に別経路かどうかを、Factoryは判定できません。検査の内容と観測方法を承認時に確認してください。検査と候補は同じcontainerで動きます。
- 承認は手続き上の統制で、本人認証ではありません。同じ利用者の権限でrunの記録を直接書き換える処理は防げません。
- 別のrunとの比較は、このリポジトリに残っている、読み取れるrunだけが対象です。編集内容が少しでも違う候補は別の候補として扱います。
