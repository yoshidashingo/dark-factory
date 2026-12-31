# 型付き業務ルールの運用

この機能は、レビュー済みの fact と rule を、GitHub Issue に紐づく型付き predicate として明示承認し、固定した preview 内で検査します。Issue・system・revision が一致する binding だけを解決します。グローバルな rule や実アプリ向けの binding は作成・有効化しません。

Python 3.12 か 3.14 を使い、dark-factory の checkout ルートから実行します。対象 repository の origin は `--issue-url` の owner/repository と一致する必要があります。

## 承認する

まず、対象 revision の根拠範囲を fact として記録し、その fact を参照する rule を記録します。各コマンドの JSON 出力にある `id` を次のコマンドで使います。

```sh
REPO=/path/to/application
REVISION="$(git -C "$REPO" rev-parse HEAD)"

PYTHONPATH=plugins/factory python3.12 -m factory.knowledge facts add \
  --repo "$REPO" --system payments.refunds --revision "$REVISION" \
  --path policy.md --start 1 --end 1 \
  --text 'Refunds up to 500 minor units may be accepted.' \
  --reviewer 'Fact Reviewer' --approve

FACT_ID='<facts add の JSON に返った id 全体>'
PYTHONPATH=plugins/factory python3.12 -m factory.knowledge rules add \
  --repo "$REPO" --system payments.refunds --fact-id "$FACT_ID" \
  --text 'Accept one refund when amount_minor is at most 500 minor units.' \
  --reviewer 'Rule Reviewer' --approve
```

次に、Issue、依存 path、上限、currency、recipe 内の acceptance check を binding します。`--approve` は必須の明示操作です。rule の文章、model の出力、テスト結果から承認を推定しません。

```sh
RULE_ID='<rules add の JSON に返った id 全体>'
PYTHONPATH=plugins/factory python3.12 -m factory.knowledge machine-rules add \
  --repo "$REPO" --revision "$REVISION" \
  --issue-url https://github.com/owner/repository/issues/123 \
  --issue-number 123 --system payments.refunds --rule-id "$RULE_ID" \
  --dependency-path src/refunds.py \
  --dependency-path tests/test_refunds.py \
  --limit-minor 500 --max-minor 10000 --currency USD \
  --check-id refund-observer \
  --recipe /absolute/path/to/preview-recipe.json \
  --reviewer 'Machine Rule Operator' --approve

BINDING_ID='<machine-rules add の JSON に返った id 全体>'
```

`FACT_ID`、`RULE_ID`、`BINDING_ID` には直前の JSON の `id` をそのまま入れます。`fact:`、`rule:`、`machine-rule:` を含む完全な ID が返るため、prefix を重ねません。`--reapprove` は同じ ticket と同じ `rule_id` の旧 binding を invalidate した後、その binding を再登録するときだけ指定します。revision が変わって新しい fact/rule ID になる場合は、旧 binding を invalidate し、新しい `rule_id` を通常の `--approve` で登録します。新しい ID に `--reapprove` は使いません。

## 現在の plan と影響を確認する

plan の解決には `--allowed-path` を明示します。fact の根拠 path と、binding に記録したすべての依存 path を繰り返し渡します。省略、path 不足、Issue・repository・system・revision の不一致は拒否されます。source を変更した後は、現在の HEAD から `REVISION` を取り直して impact を確認します。

```sh
REVISION="$(git -C "$REPO" rev-parse HEAD)"
PYTHONPATH=plugins/factory python3.12 -m factory.knowledge machine-rules list \
  --repo "$REPO" --revision "$REVISION" \
  --issue-url https://github.com/owner/repository/issues/123 \
  --issue-number 123 \
  --allowed-path policy.md \
  --allowed-path src/refunds.py \
  --allowed-path tests/test_refunds.py

PYTHONPATH=plugins/factory python3.12 -m factory.knowledge machine-rules impact \
  --repo "$REPO" --revision "$REVISION" \
  --issue-url https://github.com/owner/repository/issues/123 \
  --issue-number 123
```

依存 source、fact の根拠範囲や hash、承認済み rule、acceptance recipe が変わると、古い plan は stale になります。`impact` で差分を確認し、必要な fact/rule を再レビューした後、旧 binding を `invalidate` して新しい binding を登録します。新しい fact/rule ID を使う場合は `--approve`、同じ `rule_id` を再登録する場合だけ `--reapprove` を使います。新 revision への移動だけでは freshness を更新しません。

```sh
PYTHONPATH=plugins/factory python3.12 -m factory.knowledge machine-rules invalidate \
  --repo "$REPO" --revision "$REVISION" --id "$BINDING_ID" \
  --reviewer 'Machine Rule Operator' \
  --reason 'Source and backing fact were reviewed for the new revision.'
```

## 金額 case の意味

predicate は `amount_minor`、`single_refund`、`le` に限定されます。`min_minor` は 0、`0 ≤ limit_minor ≤ max_minor ≤ 2,147,483,647` です。金額は通貨の最小単位を表す整数で、通貨換算や小数金額は扱いません。

通常の境界 case は空の ledger (`initial_ledger: []`) から評価します。それに加えて、拒否時に既存状態が保たれることを確認する case を一つ生成し、その observer input だけ `initial_ledger: [1]` にします。`limit_minor < max_minor` なら金額 `limit_minor + 1` の `limit_plus_one_seeded`、上限と最大値が等しい場合は金額 `-1` の `negative_one_seeded` です。どちらも拒否され、ledger `[1]` と total `1` が維持されなければ失敗します。`amount_minor == limit_minor` は受理され、空の ledger からなら ledger は `[amount_minor]`、total はその金額です。上限は一件の event に適用されます。複数 refund の累積合計や既存 ledger に対する累積上限検査ではありません。

plan は最大8件の整数 case を公開します。公開 case には ID と入力金額だけが含まれ、seed と期待状態は含まれません。`expectation_sha256` は host が計算した、seed と各 case の期待 accepted/ledger/total を含む正規化済み期待値列の digest です。検証時に host は同じ predicate から期待状態を再計算し、observer の実際の `accepted` と ledger/total の両方を比較します。observer 自身の PASS flag は採用しません。

## Acceptance observer recipe

binding の `--check-id` は、recipe の `checks` 配列にある一意な `category: "acceptance"` check を選びます。その `argv` は運用者が recipe に固定した `python3 -I -c <inline code>` 形式です。`-I` で Python を isolated mode で起動し、候補 repository の observer script は実行しません。inline code は recipe から実行し、stdin には Factory が JSON case を渡します。

```json
{
  "id": "refund-observer",
  "category": "acceptance",
  "description": "Observe one refund event",
  "argv": ["python3", "-I", "-c", "<operator-authored inline Python>"]
}
```

stdin には生成された全 case を渡します。`limit_minor` が 500 の例では、通常 case に加え、seeded case の入力は `{"case_id":"limit_plus_one_seeded","amount_minor":501,"initial_ledger":[1]}` です。inline code は全 case を処理し、stdout に各 case ID を一度ずつ返してください。

```json
{
  "schema_version": 1,
  "cases": [
    {"case_id": "at_limit", "accepted": true, "ledger": [500], "total_minor": 500},
    {"case_id": "limit_plus_one_seeded", "accepted": false, "ledger": [1], "total_minor": 1}
  ]
}
```

結果の object/field 型、case ID、ledger の長さと値、total は host が検証します。拒否 case で ledger を消去したり、合計を変えたりすると不合格です。超過入力や不正な JSON、欠落・重複 case、recipe の変更も合格になりません。

CLI と境界 case のテスト例は [`tests/test_business_rules.py`](../tests/test_business_rules.py) にあります。
