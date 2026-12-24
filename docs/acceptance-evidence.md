# 受け入れの根拠

検査が合格したことと、要件の各条件を確かめたことは別です。この文書では、条件ごとの確認状況を説明します。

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
