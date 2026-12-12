# ローカル評価セット

`tests/fixtures/factory_evaluation_cases.json` は固定 corpus `factory-local-evaluation-v1` です。小さな合成コード変更として、既存ファイルの変更、新規追加、削除、複数ファイル変更を含みます。別ケースには control path による BLOCK と、BLOCK 後に別 artifact・固定理由・新しい reviewer session で PASS する retry を含めます。各 attempt は `syntax-quantity`、`path-policy` などの独立 check ID と期待 verdict を明記します。

## 実行

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py
```

既定実行は corpus の fixture attempt を採点し、JSON report を stdout に出します。`fixture_baseline` はスコア関数と fixture が一致しているかを示し、100%でも model や実運用の成功を意味しません。`--output <path>` を付けると指定したローカルファイルへ出力できます。

保存済みの結果を比較する場合は `--observations <json>` を指定します。入力はすべての case を含め、`source_kind: "model_observation"`、`run_id`、`provider`、`model` と case ごとの attempt 情報を持ちます。attempt は verdict、artifact digest、reviewer session、check ID と pass/fail を記録します。tool は各期待 verdict、check の存在と結果、BLOCK 後の新しい artifact digest、retry reason、異なる reviewer session を採点します。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py --observations /local/path/results.json
```

report は fixture score と model observation score を別々の項目に保持します。外部入力は `model_observation` / `scored_self_reported_input` として表示し、`source_verified` は `false` です。provider や run ID は tool が照合せず、raw observation や機密データを report に複製しません。GitHub、モデル、コンテナは既定実行で呼びません。

## 境界

この harness は固定 JSON に含まれる前後の合成コードと attempt 記録を採点します。候補コードを実行したり、モデルを呼んだり、Git diff を生成したりはしません。実モデル比較には、担当者が別途記録した全 case の observation を指定します。入力が欠けている場合は不完全な corpus として拒否します。
