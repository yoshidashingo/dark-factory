# acceptance-evidence

## 要件違反を受け入れ検査が見つけるか確かめる

`scripts/factory_mutation_check.py` は、合成アプリの正常版と、要件を一つだけ破った変異版を同じ検査にかけ、検査が違反に気づくかを調べます。モデルは呼びません。実行には既存の隔離プレビューを使い、対象リポジトリはGitオブジェクトから読むだけです。結果は標準出力にだけ出し、runの状態、検証レシート、承認ゲートには影響しません（`affects_gates: false`）。

1. **比較を書く。** recipeとは別のJSONに、正常版のcommit、対象の要件と条件、変異箇所を一つ、ビルド確認、変異の確認（`witness`）を書きます。

   ```json
   {"schema_version": 1, "comparison_id": "limit-strong", "base_commit": "<完全なcommit ID>",
    "target": {"requirement": "order-limit", "condition": "amount-equals-limit", "check_ids": ["accept-100"]},
    "mutation": {"path": "app.py", "before": "amount <= LIMIT", "after": "amount < LIMIT"},
    "build": ["python3", "-I", "-c", "compile(open('/workspace/app.py').read(),'app.py','exec')"],
    "witness": {"argv": ["python3", "-I", "-c", "<100を入力する確認>"], "timeout_seconds": 10}}
   ```

   - `check_ids` は、対象の条件を確かめるrecipeのacceptance検査です。該当する検査がなければ `[]` にします。
   - `build` は版ごとに実行し、30秒で時間切れになります。
   - `before` は正常版のファイル内でちょうど1か所に一致する必要があります。
   - `witness` は、違反が実際に現れる入力を受け入れ検査とは独立に確かめます。正常版で合格し、変異版でアサーションが失敗しなければ、比較は成立しません。`witness` の結果は受け入れ検査に渡しません。
   - 検査と `witness` は、**自分のアサーションが失敗したときだけ終了コード10** で終わるように書きます。接続失敗や例外など、ほかの0以外の終了コードは検査自体の失敗として扱います。

2. **比較を固定する。** `pin` はrecipeのハッシュ、ローカルイメージの不変ID、両版のハッシュを加えた計画を出力します。コンテナは起動しません。

   ```sh
   python3 scripts/factory_mutation_check.py pin --repo /path/to/target \
     --comparison comparison.json --recipe /path/to/recipe.json > plan.json
   ```

3. **実行する。** `--plan` は計画とrecipeの組で、20組まで指定できます。強い検査と弱い検査は別の計画にします。

   ```sh
   python3 scripts/factory_mutation_check.py run --repo /path/to/target \
     --plan plan.json /path/to/recipe.json --max-seconds 900
   ```

| `outcome` | 意味 |
|---|---|
| `detected` | 正常版は全件合格し、変異版で `check_ids` の検査のアサーションが失敗した |
| `missed` | 比較は成立したが、対象の検査は失敗しなかった。`reason` は、対象の検査が合格した（`target_checks_passed`）、対象の条件を確かめる検査がない（`no_check_for_condition`）、別の検査だけが失敗した（`only_other_assertions_failed`）を区別する |
| `inconclusive` | 比較が成立しなかった。`reason` と、止まった版と段階（`stopped_at`）を示す |

`failed_checks` は実際に失敗した検査、`conditions` はrecipe、両版、イメージが計画と一致したかを示します。`totals` は3種類を別々に数えるので、判定不能は検出にも未検出にも入りません。判定不能の主な理由は `recipe_changed`、`image_changed`、`base_check_failed`、`build_failed`、`start_failed`、`check_timed_out`、`check_error`、`mutation_not_shown`、`time_limit`、`interrupted`、`cleanup_unconfirmed` です。

終了コードは、すべての比較が成立すれば0（未検出を含む）、判定不能があれば1、入力が不正なら2、中断時は130または143などです。中断すると残りの比較は実行せず、`not_run` に示します。完了した比較の結果は残します。ただし、結果を出力する直前に別のシグナルを受けると、結果は表示されないことがあります。最後のコンテナの削除中に終了シグナルを受けた場合は、すべての結果がそろっていても143などで終わります。

ビルド確認、`witness`、受け入れ検査は、版ごとに新しいコンテナで動かします。1組の比較で通常は6個を順に起動します。検査が時間切れになると、その検査がコンテナ内に残っている可能性があるため、次の検査の前にコンテナを作り直します。このため、後に検査が続く時間切れ1回につき1個増えます。削除するのは、その試行が作ったコンテナだけです。削除を確認できなかったコンテナは `leftover_container` に示します。出力には検査ID、終了コード、変異箇所のパスと行番号だけを載せ、コマンド、検査の説明、変異の内容、ログは載せません。

### 限界

- 確かめられるのは、書いた一つの変異に検査が気づくかどうかだけです。変異は自動生成せず、検査の網羅性も示しません。
- 終了コード10がアサーションの失敗を表すことは、検査を書く人が守る約束です。道具は検査の中身を確かめません。
- 計画に署名はありません。いつ作ったか、作成後に書き換えていないかは確認できないため、必要なら実行前に計画をコミットし、結果の `plan_sha256` と照合してください。
- 対象は用意した合成アプリです。イメージには、既存のプレビューと同じく `python3` が必要です。
