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

`score` は試行番号、check ID、sessionの記録も採点に含みます。レビュー品質の指標としては使わないでください。常にPASSと答えるレビュアーでも90%を超えます。欠陥の検出、見落とし、誤検出は `verdict_outcomes` の件数で確認します。この形式で記録できない項目（作業者とレビュアー別のモデル、費用、時間など）を含む入力は拒否します。構成の比較には次節の手順を使います。

report は fixture score と model observation score を別々の項目に保持します。外部入力は `model_observation` / `scored_self_reported_input` として表示し、`source_verified` は `false` です。provider や run ID は tool が照合せず、raw observation や機密データを report に複製しません。GitHub、モデル、コンテナは既定実行で呼びません。

## レビュアーの構成を比較する

`scripts/factory_review_eval.py` は、既知の欠陥を見つけられるかをレビュアーの構成別に集計します。モデルは呼びません。corpus（`tests/fixtures/factory_review_quality_cases.json`）は、同じ要件に対する欠陥版と正常版の8組で、期待判定と重大度を固定しています。

1. **計画を固定する。** corpusのSHA-256、試行数、判断基準、比較する構成を記した計画を作り、レビューを実行する前に保存します。

   ```json
   {"schema_version": 1, "corpus_sha256": "<inputsが返す値>", "trials": 5,
    "criteria": {"max_critical_misses": 0, "min_detection_rate": 0.8, "max_false_block_rate": 0.2},
    "configurations": [{"id": "same", "reviewer_model": "<model>", "reviewer_effort": "<effort>"}]}
   ```

2. **レビュアーへの入力を取り出す。** `inputs` は期待判定、欠陥の説明、ケース名、組の情報を含まない入力だけを返します。corpusのファイル自体はレビュアーに見せないでください。

   ```sh
   python3 scripts/factory_review_eval.py inputs
   ```

3. **結果を記録する。** 許可を得た範囲で別途実行し、入力と試行ごとに新しいレビュアーsessionを使います。記録は `schema_version: 2`、`source_kind: "model_observation"`、計画ファイルのSHA-256を示す `plan_sha256`、`configurations` を持ちます。
   - 実行した構成は `{"id", "status": "evaluated", "results"}` とし、各結果に `input_id`、`trial`、`verdict`、`reviewer_session_id`、`observed_model`、`observed_effort`、`duration_ms`、`cost_usd` を記録します。
   - 回答を得られなかった試行は省かず、`verdict` を `null` にします。欠陥版では見落としとして数え、正常版では誤検出と合わせて `max_false_block_rate` の上限と比べます。取得できない観測値、時間、費用も `null` にします。
   - 許可されないなどの理由で実行しない構成は `{"id", "status": "not_evaluated", "reason"}` とします。

4. **集計する。**

   ```sh
   python3 scripts/factory_review_eval.py score --plan plan.json --observations results.json
   ```

出力は構成ごとに、検出率、重大度別の見落とし、誤検出率（いずれも件数と95%区間）、時間、費用、要求した設定と観測した設定の一致数を示します。要求と異なるモデルや推論設定で実行された結果が混ざる構成は `not_comparable` です。モデルや推論設定を観測できなかった件数は `unobserved` に示しますが、それだけでは結果を変えません。計画外の構成、欠けた試行、共有されたsession、計画やcorpusとハッシュが一致しない記録は拒否します。計画をレビューの前に作ったかどうかは確認できないため、計画を先にコミットするなどの記録を残してください。

`criteria_met` は事前に決めた基準を満たしたことだけを示します。既定モデルの変更を承認するものではなく、判断は人が行います（`decision: human_review_required`）。入力は自己申告で、記録の真正性は確認しません。

### 仮説と測定できる範囲

現行のFactoryは、作業者とレビュアーのsessionを分けます。同じモデルが同じ見落としをする可能性までは防ぎません。確かめたい仮説は「作業者と同じモデルのレビュアーは、別のモデルより、その作業者の欠陥を見落としやすい」です。

付属のcorpusは人が用意した合成コードなので、レビュアー単体の検出力しか測れません（`author_effect: not_measured`）。仮説を確かめるには、各モデルが書いた候補を人が判定し、`author_model` に作成モデルを記したcorpusを `--cases` で渡します。結果は `quality_by_author` に、同じモデルと別のモデルに分けて示します。8組は少なく、小さな差は判別できません。区間を見て、必要なら試行とケースを増やしてください。

Factoryの実行で指定するモデル（[対応表](runtime-controls.md#agent-runtime)）は、この手順では変わりません。

### 2026-12-24の比較計画

付属の8組を使い、Claude Codeのヘッドレス実行で比較します。次の計画は、レビューを実行する前にコミットしました。`gpt-6-luna`は、この環境に認証情報がなく実行を許可されていないため、未評価として記録します。

```json
{"schema_version": 1, "corpus_sha256": "514c3757d98eae7d8948e9af02dd5088b7583ca63cfef842153b74ff8f018c97", "trials": 3,
 "criteria": {"max_critical_misses": 0, "min_detection_rate": 0.8, "max_false_block_rate": 0.2},
 "configurations": [
  {"id": "claude-default", "reviewer_model": "claude-opus-5-5", "reviewer_effort": "max"},
  {"id": "sonnet", "reviewer_model": "claude-sonnet-5-6", "reviewer_effort": "max"},
  {"id": "haiku", "reviewer_model": "claude-haiku-5-5", "reviewer_effort": "max"},
  {"id": "codex-default", "reviewer_model": "gpt-6-luna", "reviewer_effort": "max"}]}
```

`claude-default`と`codex-default`は、この計画を作った時点で、Factoryの2つの実行方式がレビュアーに指定していた設定です（その後、CodexとClaude Codeの推論設定の既定は、どちらも`high`に変わりました）。最初の計画は既定と異なるモデルと推論設定を指定していたため、結果を記録・確認する前に中止し、この計画に置き換えました。

条件はすべての構成で同じです。空の作業フォルダー、道具なし、設定の読み込みなし、1入力1sessionとし、レビュアーには要件、パス、変更前後のコードだけを渡します。推論設定の実測値はCLIが返さないため、`null`と記録します。

### 結果と判断

2026-12-24にLinuxで、Claude Code 2.1.358を使って1構成48件、合計144件を実行しました。計画のSHA-256は `a334e3f6a07fac0d4cd3084d9e8576c8c6587a9aec3ccfd2d467a0cb555d5df7` です。

| 構成 | 欠陥の検出 | 重大な見落とし | 誤検出 | 1件の時間（中央値） | 費用の合計 |
|---|---|---|---|---|---|
| `claude-default` | 24/24（95%区間 86〜100%） | 0/12 | 0/24（0〜14%） | 11.2秒 | 1.54ドル |
| `sonnet` | 24/24（86〜100%） | 0/12 | 0/24（0〜14%） | 6.5秒 | 0.66ドル |
| `haiku` | 24/24（86〜100%） | 0/12 | 0/24（0〜14%） | 9.0秒 | 0.08ドル |
| `codex-default` | 未評価 | 未評価 | 未評価 | — | — |

回答したモデルは144件とも要求どおりでした。推論設定の実測値は得られていません。費用はCLIが報告した値です。時間は、ほかの処理と並行して測ったため目安です。

**判断: 既定の構成を維持し、仮説は追加で調べます。** 実行した3構成はどれも満点でした。付属の8組は易しく、構成の差を示せません。「どの構成でも同じ」という証拠にもなりません。候補は人が書いた合成コードなので、作業者と同じモデルのレビュアーが見落としやすいかも測れていません。費用が安いことだけを理由に、既定のレビュアーを変えないでください。

差を調べるには、各モデルが実際に書いた候補を人が判定し、もっと見つけにくい欠陥を含むcorpusが必要です。

## 境界

この harness は固定 JSON に含まれる前後の合成コードと attempt 記録を採点します。候補コードを実行したり、モデルを呼んだり、Git diff を生成したりはしません。実モデル比較には、担当者が別途記録した全 case の observation を指定します。入力が欠けている場合は不完全な corpus として拒否します。
