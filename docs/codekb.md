# リポジトリを説明する文書（CodeKB）

CodeKBは、1つのリポジトリの目的、構成、API、依存関係などを説明する9つのMarkdown文書です。各説明に、固定したコミットのファイルと行を根拠として付けます。

| コマンド | すること | モデル | 対象リポジトリの変更 |
|---|---|---|---|
| `codekb draft` | 下書きを作り、別セッションでレビューする | 使う | しない |
| `codekb show` | 下書きの全文を表示する | 使わない | しない |
| `codekb save` | 本人が端末で承認した下書きを保存する | 使わない | 9文書を置き換えてステージする |
| `codekb status` | 保存済みの文書が最新かを確認する | 使わない | しない |
| `codekb check` | 自分で用意した候補を検査する | 使わない | しない |

通常のrunがCodeKBを自動で作ることはありません。

## 作成して保存する

```sh
plugins/factory/bin/factory codekb draft --repo "$APP" --language ja --allow-model-data
plugins/factory/bin/factory codekb show --repo "$APP" --draft "$DRAFT"
plugins/factory/bin/factory codekb save --repo "$APP" --draft "$DRAFT" --approve "$DIGEST"
```

1. `draft` は、開始時のコミットのソースを、利用者が選んだモデルのCLI（`--agent-runtime` の `codex` か `claude-code`）へ送ります。`--allow-model-data` がなければ実行しません。結果には、下書きのID、`digest`、解析範囲、レビュー結果、次に実行するコマンドが入ります。
2. `show` で9文書の全文を読みます。
3. `save` は本人が自分の端末で実行します。文書ごとに全文と確認コードを表示するため、少なくとも9回の入力が必要です。50,000文字を超える文書はさらに分けます。1つでも取り消すと何も保存しません。`digest` は下書きを指定する値で、それだけでは承認になりません。

保存した9ファイルはステージされます。コミットは自分で行ってください。

端末で見えない文字を承認しないように、下書きでは次のように扱います。

- モデルが書いた文章と図の全角空白などの空白は、レビューの前に通常の空白へ置き換えます。
- 見えない文字、私用領域の文字、未割り当ての文字を含む文章と図は `invisible_character` で拒否し、作り直します。絵文字や漢字の異体字セレクターも含みます。
- ファイル名は書き換えません。上の文字や特殊な空白を含む場合、`save` の端末表示だけ `<U+3000>` のようにコードで示し、文書には元の名前を保存します。

`codekb check` はこの検査をしません。

### 作成とレビュー

- 作成者とレビュアーは毎回別のセッションです。同じセッションからの応答は拒否します。
- レビュアーは、すべての説明について、引用した行が裏付けているか、事実と推定の区別が正しいかを答え、重要な漏れを挙げます。回答が1つでも欠ければ、下書きを作らずに停止します。
- 検査に失敗した場合とレビューがBLOCKの場合は、合計3回の試行まで作り直します。前回の指摘は、次のレビュアーが1件ずつ解消を確認します。
- 3回目もBLOCKなら、終了コード1と `"status": "blocked"` を返します。その下書きは `show` で読めますが、保存できません。3回目も検査に失敗した場合は、下書きを残しません。
- 途中でモデルの呼び出しに失敗した場合も停止し、最初からやり直しになります。別のCLIへは切り替えません。

### 読む量の上限

- ソースを最大12回に分けて送り、1回は160,000バイトまでです。
- モデルは1回ずつ順番に呼び出します。分割数をNとすると、1回目の試行で合格すれば2N+1回、3回とも試行すれば最大4N+3回です。上限の12分割では最大51回になります。
- 時間と費用は、主に呼び出しの回数で決まります。1回の応答に数分以上かかることがあり、ファイルが数十個のリポジトリでも1時間を超える場合があります。1回の制限時間は30分です。作成全体の制限時間はありません。
- 進み具合は標準エラー出力に表示します。段階、分割と試行の番号、呼び出しの開始と所要時間、検査の理由コード、未解決の指摘の件数だけで、ソースやモデルの応答は表示しません。標準出力は結果のJSONだけです。失敗したときは、標準エラー出力の最後の行がエラーのJSONです。
- 全文を送ったファイルは `analyzed`、一部だけなら `skimmed`、送らなかったものは `unread` と、Factoryが記録します。モデルの申告は使いません。上限を超えそうなリポジトリでは、最上位に近いファイルを優先します。
- 秘密情報を含むと判定したファイルは送りません。判定は既知の形だけが対象で、すべての秘密情報を見つけるものではありません。
- Pythonの定義・参照は、4,000文字以下のファイルから抽出したものだけを補助として渡します。

### 下書きの保管

下書きはGitの共通ディレクトリの `dark-factory/codekb/drafts/` に、本人だけが読める権限で保存します。自動では削除しません。読み込むたびに文書を作り直して照合し、違いがあれば拒否します。署名はないため、同じ利用者の権限で記録全体を整合するように書き換えられた場合、下書き単体では検出できません。保存前に、端末に表示された内容と `digest` を確認してください。

承認の記録も同じディレクトリの `approvals/` に保存し、署名はありません。同じ利用者の権限で動くプログラムなら、端末での確認をせずに承認の記録を偽造できます。記録は、本人が承認したことの証明にはなりません。

下書きの作成後にソースか保存済みの文書が変わった場合は、保存できません。作り直してください。

## runでの利用

新しいrunは、次の条件をすべて満たすCodeKBだけを参考資料として使います。

- `codekb status` が `current` である。
- その9文書を `codekb save` で承認した記録が、このクローンにある。

渡す先は `requirements` と `spec` のworkerとreviewerだけです。`requirements` が読むソースは一部だけで、`spec` はソースを読まないため、全体像が役立ちます。以降の工程は、正確なソース、変更候補、検査結果を扱うため、要約は渡しません。

- 同じ工程のworkerとreviewerには同じ内容を渡します。
- 渡すのは合計48,000バイトまでです。文書の途中では切らず、入らない文書は名前だけを知らせます。`reverse-engineering-timestamp.md` は渡しません。
- 信頼できない参考資料として渡します。変更の根拠、承認、検査の例外にはなりません。根拠のパスにCodeKBを指定した要件は拒否します。モデルが説明を根拠のように扱うことまでは、機械的に防げません。
- 使う内容はrunの開始時に固定します。再開までに内容が変わった場合、その工程には渡しません。開始後に作ったCodeKBも、そのrunでは使いません。
- レビューでBLOCKになった成果物は、CodeKBを変更しても、同じ内容のままでは再レビューしません。
- 渡さなかった場合は、`factory status` の `codekb_reference` に工程ごとの最新の試行の理由を表示し、CodeKBなしで続行します。CodeKBがないリポジトリでは何も表示しません。
- `requirements` が質問のために中断した試行も、`paused_attempts` に利用の有無を残します。再開後のworkerは、中断した試行の要件案を受け取るためです。
- セルフホストの範囲指定があるrunには渡しません。文書が範囲外のファイルを説明しているためです。

### ほかの人が作成・承認したCodeKB

承認の記録は `git clone` や `git pull` では共有されません。ほかの人が承認してコミットした文書や、`codekb save` を使わずに作った文書は、`codekb status` で `current` と表示されても、手元のrunには渡しません。`codekb_reference` には `not_approved` と表示されます。runは通常どおり進みます。

同じ文書を手元で承認し直すコマンドはありません。runで使うには、手元で `draft`、`show`、`save` を実行して作り直してください。保存済みの文書は、端末で承認した後に新しい文書へ置き換わります。同じリポジトリのほかのworktreeでは、承認の記録を共有します。

## 最新かどうかを確認する

```sh
plugins/factory/bin/factory codekb status --repo "$APP"
```

| `status` | 意味 |
|---|---|
| `missing` | まだ作成していない |
| `current` | 作成時と `HEAD` のソースが同じで、文書と根拠も一致する |
| `stale` | 作成後にコミット済みのソースが変わった |
| `unknown` | 文書の欠落や変更、保存の中断などで確認できない。理由は `reason` に示す |

確認するのは作業フォルダーにある文書で、ステージやコミットの有無は問いません。ただし、最初の保存がステージの前に中断した場合は `unknown` になります。比較するソースはコミット済みのファイルで、コミットしていない変更は含みません。CodeKBなどFactoryが生成したファイルをコミットしても `stale` にはなりません。

`current` は、文書が作成後に変わっていないことと、根拠の行が存在することを示します。説明の正しさや、承認済みであることは示しません。runでの利用には、手元の承認の記録も必要です。記録に署名はないため、`reverse-engineering-timestamp.md` の記録まで整合するように書き換えられた場合は検出できません。

## 候補を検査する

```sh
plugins/factory/bin/factory codekb check --repo "$APP" < candidate.json
```

候補は次の形のJSONです。`documents` には下の表の8文書とすべての項目が必要です。9つ目の `reverse-engineering-timestamp.md` は、対象コミットや解析範囲を記録するためにFactoryが作ります。

```json
{
  "schema_version": 1,
  "revision": "対象コミットの完全なID",
  "language": "ja",
  "coverage": {"analyzed": ["src/"], "skimmed": ["docs/"], "unread": ["vendor/"]},
  "documents": {
    "business-overview.md": {
      "domain": {
        "items": [{
          "text": "注文の受付を扱う",
          "classification": "fact",
          "evidence": [{"path": "README.md", "start": 2, "end": 2, "quote": "注文を受け付ける"}]
        }]
      },
      "purpose": {
        "not_found": {"note": "目的の記載がない", "searched": ["README.md", "docs/"]}
      }
    }
  }
}
```

| 文書 | 項目 |
|---|---|
| `business-overview.md` | `domain`、`purpose`、`capabilities` |
| `architecture.md` | `overview`、`components`、`data_flow`、`interactions` |
| `code-structure.md` | `modules`、`files`、`patterns` |
| `api-documentation.md` | `external`、`internal`、`endpoints`、`contracts` |
| `component-inventory.md` | `components` |
| `technology-stack.md` | `languages`、`frameworks`、`libraries` |
| `dependencies.md` | `external`、`internal` |
| `code-quality-assessment.md` | `tests`、`lint`、`ci`、`documentation`、`debt` |

### 説明と根拠

- `classification` は、コードから確認できる内容を `fact`、推定を `inferred` とします。推定は文書に「推定」と表示します。
- どちらにも根拠が必要です。`quote` には、指定した行に実際にある文字列を書きます。`quote` は検査だけに使い、文書には残しません。
- 行番号はGitと同じく改行（LF）だけで数えます。`factory.knowledge` の行番号は改ページ文字なども数えるため、異なる場合があります。
- 該当するものがない項目は `not_found` に理由と確認した範囲を書きます。`unread` のファイルを含む範囲は書けません。
- `name` が必要な項目は、`capabilities`、`code-structure.md`、`api-documentation.md`、`component-inventory.md`、`technology-stack.md`、`dependencies.md` です。
- `technology-stack.md` と `dependencies.md` の `external` には `version` も必要です。不明な場合は `null` にします。
- `component-inventory.md` には `depends_on` も必要です。同じ一覧にある名前だけを指定できます。
- `architecture.md` の `components` と `interactions` には、少なくとも1つの `diagram` が必要です。Mermaidの `flowchart`、`graph`、`sequenceDiagram` を使えます。`data_flow` の図は任意です。該当するものがなく `not_found` とした項目には、図は不要です。

### 解析範囲

- `analyzed` は詳しく読んだ範囲、`skimmed` は概要だけ見た範囲、`unread` は読まなかった範囲です。フォルダーは `/` で終え、リポジトリ全体は `./` と書きます。
- 範囲が重なる場合は、より細かい指定を優先します。どこにも書かれていないファイルは `unread` として数えます。
- 全ファイルが `analyzed` で、サブモジュールがなく、上限や秘密情報の検査による除外もない場合だけ「全体」と記録します。それ以外は「一部」です。
- `unread` のファイルは根拠に使えません。
- 制御文字、秘密情報らしい文字列、典型的な指示文を名前に含むファイルは対象から除き、`unsafe_name` として数えます。

### 検査の限界

存在しない根拠、不足した項目、秘密情報らしい文字列、典型的な指示文は拒否します。図では、リンク、画像、HTML、スタイル指定と、`//`、`&`、`#`、`\` を使えません。Mermaidでの実際の表示は確認していません。拒否した場合は、理由と位置を `reason_code` と `where` に示します。

引用した行が説明を裏付けているか、重要な漏れがないか、`fact` と `inferred` の区別が正しいかは検査できません。`codekb draft` では、これらを独立レビューで確認します。`check` に合格しただけの候補は、保存できません。

## 保存の仕組み

- 9文書を `.dark-factory/codekb/` にまとめて置き換え、この9ファイルだけをステージします。コミットはしません。
- 途中で失敗した場合は、以前の版に戻します。強制終了やCtrl-Cで後片付けが終わらなかった場合は、次の保存を始めるときに復旧します。それまで `status` は `unknown` になることがあり、残った `.git/index.lock` のため `git add` なども失敗します。
- 中断後に文書が編集されていた場合は、自動で復旧せず `save_interrupted` で停止します。`.dark-factory/` の `codekb` と `.codekb-previous` を見比べ、必要な内容を別の場所へ退避してから、両方のフォルダーを削除し、`git restore .dark-factory/codekb` を実行してください。ステージ済みの版に戻り、次の保存を始められます。
- 作業の開始後にソースか保存済みの文書が変わった場合は、保存せずに停止します。
- `.dark-factory/.codekb-new` は保存中だけ使う作業用フォルダーです。中断後に残った場合は、次の保存時に中身を確認せず削除するため、編集しないでください。
- 9文書の削除をステージしただけの場合は、`uncommitted_deletion` で停止します。
- 手で編集した文書は上書きしません。元に戻すか、9文書を削除してコミットしてから作り直します。
- macOSとLinuxを対象とします。ネイティブWindowsには対応していません。
