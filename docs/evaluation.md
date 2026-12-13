# ローカル評価セット

`tests/fixtures/factory_evaluation_cases.json` は固定 corpus `factory-local-evaluation-v1` です。小さな合成コード変更として、既存ファイルの変更、新規追加、削除、複数ファイル変更を含みます。別ケースには control path による BLOCK と、BLOCK 後に別 artifact・固定理由・新しい reviewer session で PASS する retry を含めます。各 attempt は `syntax-quantity`、`path-policy` などの独立 check ID と期待 verdict を明記します。

## 実行

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py
```

既定実行はcorpusのfixture attemptを採点し、JSON reportをstdoutに出します。既定実行と任意の`--cases`入力は明示的に`corpus_identity.pinned: false`です。source commitを固定して比較する場合は、完全なcommit IDを渡します。

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py --source-commit "$SOURCE_COMMIT"
```

`--source-commit`は既定corpusだけを受け付けます。指定commit内の`tests/fixtures/factory_evaluation_cases.json` blobを読み、作業tree上の既定corpus bytesと完全一致することを確認してから評価します。short SHA、不正commit、blob欠落、fixture変更時は停止します。reportの`corpus_identity`にはpin状態、完全なcommit ID、相対path、fixture bytesのSHA-256を記録します。これはcorpusの識別だけを固定し、モデルや実案件の結果を検証するものではありません。`fixture_baseline`はスコア関数とfixtureが一致しているかを示し、100%でもmodelや実運用の成功を意味しません。`--output <path>`を付けると指定したローカルファイルへ出力できます。

保存済みの結果を比較する場合は `--observations <json>` を指定します。入力はすべての case を含め、`source_kind: "model_observation"`、`run_id`、`provider`、`model` と case ごとの attempt 情報を持ちます。attempt は verdict、artifact digest、reviewer session、check ID と pass/fail を記録します。tool は各期待 verdict、check の存在と結果、BLOCK 後の新しい artifact digest、retry reason、異なる reviewer session を採点します。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py --observations /local/path/results.json
```

report は fixture score と model observation score を別々の項目に保持します。外部入力は `model_observation` / `scored_self_reported_input` として表示し、`source_verified` は `false` です。provider や run ID は tool が照合せず、raw observation や機密データを report に複製しません。GitHub、モデル、コンテナは既定実行で呼びません。

## 境界

この harness は固定 JSON に含まれる前後の合成コードと attempt 記録を採点します。候補コードを実行したり、モデルを呼んだり、Git diff を生成したりはしません。実モデル比較には、担当者が別途記録した全 case の observation を指定します。入力が欠けている場合は不完全な corpus として拒否します。
