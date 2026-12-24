# 要求と業務知識の追跡

保存済みの記録を読んで対応をたどる二つの照会です。どちらも標準入力の JSON を受け取り、JSON を返します。作業ツリー、インデックス、run、知識、グラフ、外部の Issue は変更しません。モデルも呼び出しません。

## 分割した Issue を統合後の元要求まで追う

`domain split` で分けた子 Issue が、指定した統合コミットで元の要求を満たすかを調べます。子 Issue の完了や依存関係の順序は根拠にしません。

```sh
"$FACTORY" domain integration --repo "$APP" < integration.json
```

```json
{
  "split": {
    "request": "split に渡した request",
    "issues": ["split が返した issues をそのまま入れる"],
    "exclusions": [{"requirement": "req-…", "reason": "次の版で扱う", "confirmation": "知識ID"}]
  },
  "integration_commit": "統合先の完全なコミットID",
  "children": [
    {"id": "issue-1", "repository": "owner/repo", "issue_number": 12, "draft_sha256": "…",
     "run_id": "…", "links": {"req-…": ["REQ-001"]}}
  ],
  "verifications": [{"children": ["issue-1"], "run_id": "…"}],
  "joint_checks": [{"id": "order-flow", "recipe_sha256": "…", "requirements": ["req-…"], "confirmation": "知識ID"}],
  "joint_checks_not_needed": [{"requirement": "req-…", "reason": "…", "confirmation": "知識ID"}]
}
```

必須なのは `split` と `integration_commit` です。`children` を省いて一度実行すると、各案の `draft_sha256` が返ります。案と実際の Issue の対応を確認してから、その値を `children` に記録します。案の内容が変わると値も変わり、その対応だけが `mapping_outdated` になります。

元要求は `request` から毎回計算し直します。要求 ID、基準 ID、検査 ID は子ごとに照合し、同じ ID を持つ別の子の結果は使いません。`links` は、元要求と子の要求 ID の対応です。省くと、その子の全要求を元要求の条件にします。

### 子の証跡

`run_id` で指定した run を読みます。run の Issue が対応表と違えば使いません。run が手元になければ、HEAD にコミット済みの `.dark-factory/issues/issue-<番号>.json` を使います。どちらを読めたかは `evidence` に出ます。新しい clone に非公開の run はないため、確認できる範囲は Issue 資産とレシートに限られます。

検証済みコミットが統合コミットの祖先なら、統合済みとします。祖先でない場合は次のように扱います。

- 子が変えたファイルが統合先で一つも変わっていなければ `not_integrated` です。
- それ以外の squash や別系統への適用は `integration_unconfirmed` です。適用後のコミットを `applied_as` に、承認済みの決定を `decision` に指定してください。決定の本文には `統合済み: owner/repo#12 の <検証済みコミット> を <適用後のコミット> に適用` のような行が必要です。

### 統合コミットでの再検証

`verifications` には run かレシート（`"receipt": {…}`）を渡します。使うのは、次のどれかで統合コミットに結び付く結果だけです。

- run またはレシートの候補コミットが統合コミットと同じ。
- run の基点が統合コミットで、`baseline_mode: compare` の検査を基点でも実行している。
- 子の検証済みコミット自体が統合コミットと同じ。この場合は再検証が要りません。

検査名が同じでも、レシピの digest か検査の実行内容が一致しなければ使いません。検査だけが失敗して止まった run の結果も、検査ごとに読みます。レビューや承認が済んでいない run からは、失敗だけを読みます。レシートは、対応する run が手元にあれば照合します。対応する run がないレシートは、自身の digest しか確かめられず、誰でも書き換えられます。その結果は検査では `unconfirmed`、要求では `result_unconfirmed` となり、`integrity_only` の表示が付きます。統合コミットを自分で検証したと記す Issue 資産も同じ扱いで、表示は `unsigned_asset` です。どちらも、それだけでは全体を `complete` にしません。run がある環境で照会するか、手元で検査を実行してください。

レシピのイメージ名が同じでも、作り直されたイメージでは別の検査が動くかもしれません。そのため、実際に使ったイメージのIDも比べます。

- 子の検証と違うイメージでの合格は `image_differs` です。
- どちらかにイメージIDの記録がなければ `image_unknown` です。古い run、イメージIDを記録しない実行環境、Issue 資産が該当します。

どちらも `result_unconfirmed` になり、`summary` と `image_differences` に両方のイメージと run を示します。失敗は、イメージが違っても失敗として扱います。先に進むには、子と同じイメージで検査し直すか、別のイメージでよいことを人が承認してください。承認する場合は、`children` の `image_confirmation` に決定の知識IDを指定します。決定の本文には `イメージ更新: owner/repo#12 <子のイメージID> <統合側のイメージID>` の行が必要です。イメージIDの記録がない側には、子なら検証済みコミット、統合側なら run ID を書きます。必要な行は `summary` にも出ます。承認で合格とした要求には `image_change_approved` が付きます。

両方のイメージIDを書いた承認は、その Issue について、同じイメージの組み合わせなら後の統合コミットにも効きます。コミットか run ID で代用した承認は、その証跡にしか効きません。

結合検査には、比べる相手の検証がありません。使ったイメージは `verifications` の `image_id` で確認してください。

`joint_checks` には、子をまたぐ結合検査と、それを必要とする元要求を書きます。使うのは、レシピの digest が一致し、リポジトリが担当する子と同じで、`verifications` の `children` に担当する子がすべて入っている結果だけです。

このツールは、検査が何を確かめるかまでは判断できません。結合検査として受け入れた検査は `summary` に出るので、子を組み合わせた動作を本当に確かめる検査か、人が確認してください。次の検査は、子ごとの検査と区別できないため、結合検査として受け付けません。

- どれかの子が自分の基準に使う検査。元要求を担当しない子の検査も含みます。
- 名前を変えても、実行するコマンド（`argv`）が同じ検査。`category`、制限時間、説明、受け入れ契約、レシピの起動設定が違っていても、同じ検査とみなします。

比べるのは `argv` の一致だけです。引数を足す、シェルで包むなど、書き方を変えた同じ内容の検査は見分けられません。

それでも結合検査として使うなら、`confirmation` に承認済みの決定を指定します。決定の本文には `結合検査: req-… <検査ID> <recipe_sha256> owner/repo#12 owner/repo#13` のような行が必要です。`pytest` のように同じコマンドで全体を検査している場合も、この決定が要ります。必要な行は `summary` にも出ます。

複数の子が担当する要求に結合検査の指定がないか、受け付けられないと、`joint_check_missing` になり、全体は `complete` になりません。結合検査が不要なら、`joint_checks_not_needed` に理由と承認済みの決定を指定します。決定の本文には `結合検査不要: req-… owner/repo#12 owner/repo#13` のような行が必要です。

どちらの決定も、その要求を担当する Issue を一行にすべて書いてください。担当する子が増えるか、別の Issue に変わると、`decision_does_not_name_children` となり、新しい決定が必要です。

### 照会に書かなかった失敗

手元の run に統合コミットでの失敗があれば、`verifications` に書かれていなくても `local_failures` と `summary` に示します。判定に使う検査と同じコマンド（`argv`）の失敗（`same_check` が `true`）なら、その要求は `integration_check_failed` になります。検査の名前、イメージ、制限時間、起動設定が違っていても同じです。照会に書いた run の失敗も同じように扱います。コマンドが分からない場合は、同じ検査 ID の失敗を同じ検査の失敗とみなします。

違うコマンドの失敗は表示だけです。別の変更のために追加した検査は、変更前の基点で失敗するのが普通だからです。

同じコミットで後から合格しても、失敗は消えません。合格するまで繰り返しただけでは、失敗の説明にならないからです。コードの問題なら、修正して新しい統合コミットを検証してください。壊れたイメージや短すぎる制限時間など、コード以外の原因なら、次のどちらも必要です。

- 統合コミットでの、使える合格の結果。
- 原因を確かめた人が承認した決定。本文には `失敗の確認済み: <run ID> <検査ID>` の行を書きます。必要な行は `summary` にも出ます。 この行はコミットを示しません。同じrunの同じ検査が基準と候補の両方のコミットで失敗していれば、両方に効きます。承認する前に、両方の原因を確かめてください。

決定は `failure_confirmations` に `{"run_id": "…", "check_id": "…", "confirmation": "知識ID"}` の形で指定します。確認済みの失敗は `reviewed_failures` と `summary` に残ります。

探すのは、この環境に保存された run だけです。別の環境での失敗と、読めない run の中身は分かりません。読めない run には、データベースがないものとシンボリックリンクも含みます。件数は `unreadable_local_runs` と `summary` に出ます。`summary` の先頭行には、照会に書かなかった失敗の件数も付きます。

### 判定

| 状態 | 意味 |
|---|---|
| `met` | 担当する子がすべて統合され、必要な検査が統合コミットで合格 |
| `excluded` | 理由と承認済みの決定がある対象外。達成件数には加えない |
| `exclusion_unconfirmed` | 対象外の理由か決定がない |
| `unassigned` | 担当する案か、実際の Issue がない |
| `mapping_outdated` | 対応を記録した後に案が変わった |
| `evidence_missing` | 証跡がない、壊れている、別の Issue のもの、または検査のない基準がある |
| `partially_approved` | 検証までの承認が済んでいない。`through` が承認済みの工程 |
| `check_failed` | 子の検証で検査が失敗 |
| `not_integrated` / `integration_unconfirmed` | 未統合 / 統合を確認できない |
| `reverification_pending` | 統合コミットで使える結果がない |
| `result_unconfirmed` | 合格の根拠が、手元に run のないレシートか Issue 資産だけ |
| `joint_check_missing` | 複数の子が担当するのに、使える結合検査も不要とする決定もない。または指定した結合検査を受け付けられない |
| `integration_check_failed` | 単独では合格した検査か結合検査が、統合コミットで失敗 |

対象外の決定は `domain apply` で承認し、コミットします。本文には `対象外: req-…` で始まる行が必要です。一行に複数の ID を書けます。背景や見出しのように変更か判断できない文も元要求の一覧に入るので、案に対応付けるか、対象外にしてください。

全要求が `met` か `excluded`、少なくとも一件が `met`、全部の子が `met` で、説明のつかない失敗がないときだけ、全体が `complete` になります。`summary` は人が読むための要約です。

Issue 資産は形式を検査しますが、署名はありません。コミットできる人は書き換えられます。子の証跡に使った要求には、要約にも `[unsigned_asset]` が付きます。Issue 資産にはイメージIDがないため、統合コミットでの再検証を手元の run で確認できても、前述のイメージの承認がなければ `complete` になりません。重要な判断では、子の元の run も確認してください。

## 業務知識と実装を双方向にたどる

承認してコミットした業務知識と、HEAD の Python コードの対応を調べます。

```sh
printf '%s' '{"label":"確定","context":"受注"}' | "$FACTORY" domain trace --repo "$APP"
printf '%s' '{"paths":["src/orders.py"]}' | "$FACTORY" domain trace --repo "$APP"
```

照会には `id`、`label`（必要なら `context`）、`paths`、`symbol`（必要なら `path`）のどれかを指定します。同じ用語が複数の業務領域にあると、`ambiguous` と候補だけを返します。`repository` に `owner/repo` を付けると、origin が違う場合は何も照合しません。

### 関係の種類

| `relation` | 意味 |
|---|---|
| `quoted_from` | 承認時に引用した文書やコードの行。説明の出典であり、実装とは限らない |
| `user_statement` | 根拠が利用者の発言。本文は出力しない |
| `evidence_in_definition` | 引用した行を含む関数、クラス、モジュール変数。デコレーター、直前に同じ字下げで続くコメント、変数の代入全体も含む |
| `referenced_by` | その定義を参照する場所。一段だけたどる |
| `related_knowledge` | 承認済みの知識どうしの関係 |
| `name_candidate` | 名前か文字列が一致しただけの候補 |

`state` は三つです。

- `confirmed` は、承認済みの根拠が変わっておらず、その行が定義の範囲内にあることを示します。その定義が規則を正しく実行することまで、誰かが承認したという意味ではありません。
- `inferred` は推定です。`name_candidate` と `referenced_by` は常に推定です。
- `needs_recheck` は、根拠のファイルが変わったか消えた、または知識が取り下げられた古い対応です。承認時の位置とコミットを表示し、新しい行や同名の関数へは付け替えません。根拠と同じファイルの別の行が変わっただけでも、再確認の対象になります（`file_changed`）。有効な知識のコードの根拠が古い間は、呼び出し元や移動先を特定できません。そのため、ファイルやシンボルからの照会はすべて `scope_complete` が `false` になり、`unresolved` の `knowledge_needs_recheck` に対象の知識を示します。

`via` をたどると、参照から定義、定義から出典へ戻れます。別の業務領域の根拠を含む同名の定義は候補に加えず、件数だけを `excluded_other_context` に示します。

### 見つからない場合

`none_in_analyzed_scope` は、解析した範囲に関係がなかったことを示します。影響がないという保証ではありません。除外したファイル、解析できない Python、他の言語、動的な呼び出しなどがあれば `unknown` になります。関係が見つかっていても、`scope_complete` が `false` なら続きがあるかもしれません。

欠けた範囲は `analysis` と `unresolved` で確認できます。`orders.confirm()` のような属性呼び出しと、`import` 文で別モジュールから再公開した名前（別名を含む）、モジュール直下の単純な代入で付けた別名（`settle = confirm`、`settle = orders.confirm`）は解決せず、`unresolved` に場所を示します。

ラッパー関数、`partial(...)` やデコレーターによる包装、条件式、タプルの代入、`:=`、辞書などの入れ物、クラス属性、関数内の別名、値として渡したモジュールを通した呼び出し元は、たどらず、`unresolved` にも出しません。`scope_complete` が `true` でも、こうした呼び出し元は残っているかもしれません。

ソースグラフと同じ上限を使うため、4,000 文字を超える Python ファイルは解析しません。

引用した行が一つの定義に収まらなければ、どの定義にも結び付けません。複数の関数にまたがる行、離れたコメント、`LOW = HIGH = 3` のように複数の名前が共有する代入などです。この場合は `unresolved` の `evidence_outside_definition` に対象の知識を示します。そのファイルと、そのファイルにある名前を使うファイルからの照会は、`scope_complete` が `false` になります。引用元のファイルの名前を使わないファイルは、影響を受けません。前述の「たどらない呼び出し元」を除けば、そこにある定義の呼び出し元ではないと分かるからです。

存在しないパスは `not_in_commit`、解析対象から外れたファイルは `not_analyzed`、未登録の知識は `knowledge_not_found`、知識のないリポジトリは `knowledge_not_configured` と区別します。ステージしただけの知識は使わず、`knowledge_uncommitted` で知らせます。
