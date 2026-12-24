# リポジトリを説明する文書（CodeKB）

CodeKBは、1つのリポジトリの目的、構成、API、依存関係などを説明する9つのMarkdown文書です。各説明に、固定したコミットのファイルと行を根拠として付けます。

**文書の作成・独立レビュー・承認と保存は、`draft`・`show`・`save` の3つのコマンドで行います。** 作成には選択した既存のモデルCLI（CodexまたはClaude Code）を使いますが、`status` と `check` はモデルを呼び出さず、ファイルも変更しません（[#96](https://github.com/yoshidashingo/dark-factory/issues/96)）。

## 文書を作成・レビュー・保存する

```sh
plugins/factory/bin/factory codekb draft --repo "$APP" --language ja --allow-model-data
plugins/factory/bin/factory codekb show  --repo "$APP" --draft <DRAFT_ID>
plugins/factory/bin/factory codekb save  --repo "$APP" --draft <DRAFT_ID> --approve <DIGEST>
```

`draft` は `--language ja|en` と `--allow-model-data` が必須です。`--allow-model-data` がなければモデルを一度も呼ばずに停止します。モデルの実行環境は既定の Codex、または `--agent-runtime claude-code` で選びます。失敗しても別の実行環境へ自動で切り替えません。

`draft` の流れは次のとおりです。

1. 開始時のソースと保存済みCodeKBの状態を `codekb.snapshot` で記録します。以後の解析はそのコミットだけを読みます。
2. 対象ファイルは `codekb._source_files` と同じ規則で選び、秘密情報を含むと判定されたファイルなどは対象から除きます。各ファイルは `sources.read_pinned_blob` で全文を読み、上限に収まる範囲でworkerへの依頼を分割します。1回の依頼は最大24ファイル・本文128 KiB、1回の下書きで調査の依頼は最大12回です。これらを超えたファイルは `unread` になります。解析範囲（`coverage`）はモデルに申告させず、全文を渡したファイルを `analyzed`、渡していないファイルを `unread` としてプログラムが作ります。上限で読まなかったファイルがある場合、解析範囲は「一部」になります。
3. workerの調査結果から、`codekb.build` が受け付ける形の候補（8文書）を組み立てます。9つ目の `reverse-engineering-timestamp.md` は既存の `codekb.build` が作ります。根拠のパス・行・引用や文書の項目が検査に通らなければ、`reason_code` と `where` をworkerに返して直させます。
4. 検査に通った候補を、workerとは別セッションのreviewerが確認します。reviewerには候補の各説明のID、引用した行の実文、解析範囲、ファイル一覧を渡し、workerの自己評価は渡しません。reviewerは全IDを過不足なく扱い、引用した行が説明を裏付けるか、重要な漏れがないか、`fact` と `inferred` の区別が正しいかを確認します。BLOCKの場合は指摘にIDを付け、次のreviewerに前回の指摘IDを渡して1件ずつ解消したかを答えさせます。IDの欠落や未回答・未解消のままPASSにすることはできません。
5. 検査失敗とBLOCKによる作り直しは、初回を含めて最大3回の試行です。超えた場合は停止し、理由を返します。1回の `draft` で使うモデル呼び出しは最大64回です。
6. レビューがPASSになった下書きを、Gitの共通メタデータ配下の `repo.state_dir` にある `codekb-drafts` に保存します。フォルダーは `0700`、ファイルは `0600` です。`draft` は下書きID、digest、対象コミット、レビュー結果、解析範囲、次に実行する `show` と `save` のコマンドをJSONで返します。

下書きは次の内容をまとめたdigestで保護されます。候補、9文書のバイト列、作成日時（`created_at`）、開始時のスナップショット、レビュー結果です。`show` はモデルを呼ばず、何も変更せずに、9文書の全文、レビュー結果、解析範囲、digestを返します。

`save` は、レビューがPASSであることと、`--approve` が下書きのdigestと一致することを確認してから、端末で利用者本人に9文書の全文を確認してもらいます。確認は1回あたり60,000文字までなので、文書ごと、必要ならさらに分割して全文を表示します。1つでも取り消された場合は何も保存しません。確認後に下書きを作り直して照合し、1バイトでも違えば停止します。そのうえで `codekb.save` を呼び、9文書を `.dark-factory/codekb/` に保存してステージします。

- digestは承認の代わりになりません。モデルも計算できる値なので、端末での確認を必ず行います。確認を省く引数や環境変数はありません。
- 下書きの候補、レビュー結果、`created_at` を書き換えるとdigestと一致しなくなり、`show` と `save` は拒否します。不正なIDやシンボリックリンクも読み込み時に拒否します。
- 作成中または確認中にソースか保存済みのCodeKBが変わった場合、`save` は保存せずに停止します。
- 自動ではcommitもpushもしません。
- 解析対象のコードや文書はデータとして扱い、書かれた指示には従いません。対象のテスト、ビルド、プログラムは実行しません。
- 偽のagentを使った試験で確かめられるのは、ソースがデータとして渡され、指示として扱われていないところまでです。実際のモデルが指示文に従わないことや、作成品の品質までは証明できません。

`save` の確認は、表示された内容と保存される内容が同じであることを利用者に確かめてもらうためのものです。端末のない環境や自動化からは実行できません。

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

参考資料として使えるのは `current` のときだけです。確認するのは作業フォルダーにある文書で、ステージやコミットの有無は問いません。ただし、最初の保存がステージの前に中断した場合は `unknown` になります。比較するソースはコミット済みのファイルで、コミットしていない変更は含みません。CodeKBなどFactoryが生成したファイルをコミットしても `stale` にはなりません。

`current` は、文書が作成後に変わっていないことと、根拠の行が存在することを示します。説明の正しさや、承認済みであることは示しません。記録に署名はないため、`reverse-engineering-timestamp.md` の記録まで整合するように書き換えられた場合は検出できません。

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

引用した行が説明を裏付けているか、重要な漏れがないか、`fact` と `inferred` の区別が正しいかは検査できません。これらは独立レビューで確認する必要があります。

## 保存の仕組み

保存処理は `codekb save` から呼び出します。利用者が端末で全文を確認し、digestが一致した下書きだけを保存します。

- 9文書を `.dark-factory/codekb/` にまとめて置き換え、この9ファイルだけをステージします。コミットはしません。
- 途中で失敗した場合は、以前の版に戻します。強制終了やCtrl-Cで後片付けが終わらなかった場合は、次の保存を始めるときに復旧します。それまで `status` は `unknown` になることがあり、残った `.git/index.lock` のため `git add` なども失敗します。
- 中断後に文書が編集されていた場合は、自動で復旧せず `save_interrupted` で停止します。`.dark-factory/` の `codekb` と `.codekb-previous` を見比べ、必要な内容を別の場所へ退避してから、両方のフォルダーを削除し、`git restore .dark-factory/codekb` を実行してください。ステージ済みの版に戻り、次の保存を始められます。
- 作業の開始後にソースか保存済みの文書が変わった場合は、保存せずに停止します。
- `.dark-factory/.codekb-new` は保存中だけ使う作業用フォルダーです。中断後に残った場合は、次の保存時に中身を確認せず削除するため、編集しないでください。
- 9文書の削除をステージしただけの場合は、`uncommitted_deletion` で停止します。
- 手で編集した文書は上書きしません。元に戻すか、9文書を削除してコミットしてから作り直します。
- macOSとLinuxを対象とします。ネイティブWindowsには対応していません。
