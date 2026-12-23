# リポジトリを説明する文書（CodeKB）

CodeKBは、1つのリポジトリの目的、構成、API、依存関係などを説明する9つのMarkdown文書です。各説明に、固定したコミットのファイルと行を根拠として付けます。

**現在使えるのは、候補の検査と、保存済みの文書が最新かどうかの確認だけです。** 文書の自動作成、独立レビュー、承認と保存のコマンドはまだありません（[#96](https://github.com/yoshidashingo/dark-factory/issues/96)）。どちらのコマンドもモデルを呼び出さず、ファイルを変更しません。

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

保存処理は、今後の承認手順から使うために実装してあります。コマンドからは呼び出せません。

- 9文書を `.dark-factory/codekb/` にまとめて置き換え、この9ファイルだけをステージします。コミットはしません。
- 途中で失敗した場合は、以前の版に戻します。強制終了やCtrl-Cで後片付けが終わらなかった場合は、次の保存を始めるときに復旧します。それまで `status` は `unknown` になることがあり、残った `.git/index.lock` のため `git add` なども失敗します。
- 中断後に文書が編集されていた場合は、自動で復旧せず `save_interrupted` で停止します。`.dark-factory/` の `codekb` と `.codekb-previous` を見比べ、必要な内容を別の場所へ退避してから、両方のフォルダーを削除し、`git restore .dark-factory/codekb` を実行してください。ステージ済みの版に戻り、次の保存を始められます。
- 作業の開始後にソースか保存済みの文書が変わった場合は、保存せずに停止します。
- `.dark-factory/.codekb-new` は保存中だけ使う作業用フォルダーです。中断後に残った場合は、次の保存時に中身を確認せず削除するため、編集しないでください。
- 9文書の削除をステージしただけの場合は、`uncommitted_deletion` で停止します。
- 手で編集した文書は上書きしません。元に戻すか、9文書を削除してコミットしてから作り直します。
- macOSとLinuxを対象とします。ネイティブWindowsには対応していません。
