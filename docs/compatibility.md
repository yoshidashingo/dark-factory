# 互換性の確認結果

配布物を導入し、更新し、使えるところまでを、どの環境で確かめたかの記録です。確認の種類は次の3つに分けます。

- **実行**: その環境で実際に動かした結果です。
- **代替**: 模擬の端末やコンテナで確かめた結果です。その環境で動いた証拠にはなりません。
- **未確認**: 動かしていません。

## Factoryを動かすPythonの版

対応する版は Python 3.12 と 3.14 だけです。対象アプリの言語やPythonの版は制限しません（レシピのイメージはそのまま使えます）。

| Factoryを起動した版 | 動作 |
|---|---|
| 3.12、3.14 | 対応 |
| 3.11以前 | 理由と直し方を示して停止（終了コード2） |
| 3.13、3.15以降 | 対象外で未確認。標準エラーに警告を出して実行 |

3.11以前を使っていた場合は、3.14か3.12を導入してください。`plugins/factory/launcher/factory` を直接起動すると、`python3` が古くても、`PATH` にある `python3.14`、`python3.12` の順で起動し直します。`python3.11` のように版を名前で指定した場合と、`python -m factory` で起動した場合は、起動し直さずに停止します。ダウンロードや設定の変更はしません。3.14では、この変更を確認していません。

3.13や3.15以降では、JSONのエラーや進行状況を標準エラーに出す前に警告の1行が入ります。標準エラー全体をJSONとして読む処理は失敗します。標準出力には混ざりません。

下の記録にある版は、確認した時点のものです。

## 環境ごとの状況

| 環境 | 導入と更新 | グラフ生成まで | 要件整理以降 | 端末での本人確認 |
|---|---|---|---|---|
| Linux x86_64（Ubuntu 24.04のコンテナ）。0.15.0の結果で、0.16.0、0.17.0、0.17.1、0.17.2は未確認。0.17.4は[次の節](#0174で確かめたこと) | 実行 | 実行（実モデル） | 代替（模擬のモデル）。プレビューは実際のDockerでも実行 | 代替（疑似端末） |
| macOS arm64 | 0.14系と0.17.4で実行。0.15.0、0.16.0、0.17.0、0.17.1、0.17.2は未確認（0.17.2は0.17.4への更新元としてだけ使用） | 0.15.0、0.16.0、0.17.0、0.17.1、0.17.2、0.17.4は未確認 | 未確認 | 未確認 |
| WSL | 未確認 | 未確認 | 未確認 | 未確認 |
| ネイティブWindows | 非対応 | 非対応 | 非対応 | 非対応 |
| OpenCode v2.7.0（0.17.4、Linux x86_64とmacOS arm64） | 実行 | 未確認 | 未確認 | 未確認 |

[OpenCode用ZIP](packaging.md#install-the-opencode-package)は8つのローカルスキルとFactory CLIを提供します。モデルを使う工程は引き続きCodex CLIまたはClaude Codeで実行します。

0.15.0の検証環境は、Linuxのコンテナだけでした。0.16.0、0.17.0、0.17.1、0.17.2の全テストと、実際のCLIでの導入と更新の結果は、この文書にまだ記録していないので、表では未確認としています。0.16.0について記録したのは、[0.15.0へ戻すときの動き](#0160から0150へ戻すとき)だけです。WSLは、どの版でも確認していません。WSLはLinuxと同じ経路で動く想定ですが、端末での本人確認、ファイルロック、一時ファイルの後始末は、WSLで確かめるまで動作確認済みとは扱いません。[対応環境](runtime-controls.md#platforms)も参照してください。

## implementのレビューで追加するファイル

0.18.4より後の版は、`implement` のレビューが `insufficient_context` で求めた未提示ファイルを足して、1回だけ再レビューします（[詳細](runtime-controls.md)）。記録の形式は変えていません。以前の版で保存したrunは、そのまま読めます。

このあと0.18.4以前へ戻すと、追加の記録は無視されます。その版で実行する `implement` の試行には8件の選択だけが渡るので、同じ理由の `BLOCK` が繰り返されることがあります。

## 確認できない記述の一覧

0.18.5より後の版は、成果物から確認できないIssueの記述（読むファイルの範囲、作業手順、開始点）を、要件とは別の `unverified_statements` に記録します（[詳細](runtime-controls.md)）。この記録がない以前のrunは、そのまま読めます。

以前の版へ戻すときは、次に注意してください。これはコードから分かることで、以前の版では実行して確かめていません。

- 一覧があるrunは読めますが、以前の版は一覧を使わず、表示もしません。後の工程のレビューが、その記述を理由に `BLOCK` することがあります。
- 一覧がある確認質問を保存しているrun（回答待ちと、回答後で `requirements` が合格する前）と、`start_point_mismatch` で失敗した試行があるrunは、読み込めません。

0.18.8より後の版は、対象外を列挙した記述も `scope_exclusion` として一覧に記録します。以前の版へ戻すと、次のようになります（コードから分かることで、実行して確かめていません）。

- 以前の版の `status` と、新たに作る report は、この種類の行を表示しません。
- この種類を含む確認質問を保存しているrunは、読み込めません。

また、0.18.8より後の版は、プログラムとスタイルシートのファイル名の `token`、`password`、`passwd` だけでは分析を止めません（[詳細](runtime-controls.md#files-that-stop-source-analysis)）。そのようなファイルを含むコミットのrunは、以前の版では後の工程がパスを拒否するため、そのまま続けられないことがあります。

## reportのレビュー

0.18.6より後の版は、`report` のレビュアーに、ホストが作った本文であることと、意図して渡していない内容を伝え、回帰検査の結果を追加で渡します。保存する形式は変えていません。report の本文も変えていないため、以前の版で `BLOCK` になった report は、更新後に再実行しても同一の成果物として拒否されます（[詳細](runtime-controls.md)）。

## 0.18.4の件数の上限

1つのrunで扱える要件を12件から24件に、受け入れ条件を20件から40件に増やしました。これより少ない件数の以前のrunは、記録を変えずに読めます。

0.18.3以前は、12件を超える要件か20件を超える受け入れ条件を持つrunを正しく扱えません。確かめた例（要件24件、受け入れ条件40件で `spec` まで合格したrun）では、0.18.1の版番号を持つ `450f8b9` で読み込みと `implement` は動きましたが、`status` の受け入れ条件の対応は `unavailable` になりました。0.18.3（`98d4c87`）でも同じでした。そのようなrunは、0.18.4以降で最後まで進めてください。

次のrunも0.18.4以降で扱ってください。`v0.18.1`、`450f8b9`、0.18.3（`98d4c87`）で確かめました。

- `requirements` の `BLOCK` で10件を超える修復の指摘を記録したrunは、要件が12件以下でも読み込めません（`Requirement repair evidence is inconsistent`）。`status` も失敗します。
- 要件が12件を超える `BLOCK` の試行は、`status` は読めますが、`requirement-evidence` が失敗します。
- 1つの試行で256件を超える検査IDを記録したrun（`verify` で起こりえます。最大は264件）は、読み込めません。上限を320件に上げました。これはコードから分かることで、以前の版では実行して確かめていません。

## 0.18.0の名前の変更

0.18.0で、リポジトリ、マーケットプレイス、表示の名前を `factory` / `Factory` に変えました。プラグイン名、CLI、ZIPの名前は変わりません。

| 対象 | 0.17.x以前 | 0.18.0以降 |
|---|---|---|
| リポジトリ | `yoshidashingo/dark-factory` | `yoshidashingo/factory` |
| プラグインの指定 | `factory@dark-factory` | `factory@factory` |
| 環境変数 | `DARK_FACTORY_AGENT_RUNTIME`、`DARK_FACTORY_AUTH_DIR` | `FACTORY_AGENT_RUNTIME`、`FACTORY_AUTH_DIR`。以前の名前も読み、両方あるときは新しい名前を使う |
| previewのコンテナ名 | `dark-factory-preview-…` | `factory-preview-…` |

- 保存先（`~/.config/dark-factory/`、snapshot、Gitディレクトリと `codekb/` の中）と、記録の種類名は変えていません。名前の変更は、以前の版のrun、承認、previewの記録に影響しません。ただし0.18.0では判定規則も変わるため、変更リスクの版 `1`〜`3` のreportが `medium` か `high` のrunは、previewや配信に進めず、発行済みのreceiptの検証も失敗します。新しいrunを始めてください（[変更リスク](change-risk.md)）。
- 導入済みのClaude CodeとCodexは、[READMEの手順](../README-ja.md)で一度削除してから入れ直します。プラグインの置き場所が変わるので、その場所を直接指すhookは直してください。OpenCodeは、新しいZIPを展開して登録先を差し替えます。
- ローカルのフォルダーで登録した旧登録は、Claude Code 2.1.358で更新コマンドを実行すると、`factory@dark-factory` という名前のまま0.18.0に更新されました（Linux x86_64、隔離した設定フォルダー）。GitHubのURLで登録した場合と、Codexでの動きは確かめていません。
- 入れ直しの手順は、Claude Code 2.1.358で0.17.4の配布ZIPから確かめました（Linux x86_64）。Codexの手順は、実際のCLIでは確かめていません。
- 0.17.x以前に戻すときは、`factory` の登録を削除してから、その版の配布ZIPを展開したフォルダーを登録し、`factory@dark-factory` を入れます。以前の版は `FACTORY_` で始まる環境変数を読みません。
- このリポジトリ自身を対象にした実行中のrunがある場合は、終わるまでoriginのURLとcloneのフォルダー名を変えないでください。

## 0.17.4で確かめたこと

対象は、公開した `v0.17.4` と同じコミット `a5638b9d6dcc41a916ac076e4823e7a18eb5aafa` です。確かめた日は、Linuxが2026-12-30、macOSが2026-12-30から31日の間です（日本時間）。結果は[#196](https://github.com/yoshidashingo/factory/pull/196)と[リリースノート](https://github.com/yoshidashingo/factory/releases/tag/v0.17.4)にも記録しています。

| 環境 | 確かめたこと | 結果 |
|---|---|---|
| Linux x86_64、Python 3.11.18、3.12.3、3.13.18、3.14.6 | 全テスト | それぞれ1,548件。失敗0件、スキップ11件 |
| Linux x86_64、Python 3.14.6 | 実際のDockerとLeanを使う8モジュールのテスト | 成功 |
| Linux x86_64、Python 3.13と3.14 | OpenCode 2.7.0の実際のCLIでの新規導入と更新 | 成功 |
| macOS arm64、Python 3.14.6 | Claude Code 2.1.351とCodex 0.162.1の実際のCLIでの新規導入と、0.17.2からの更新 | 成功 |
| macOS arm64、Python 3.14.6、Claudeのサンドボックスの中 | 全テスト | 1,548件のうち33件が失敗かエラー、スキップ11件。29件の原因はサンドボックスの制限（ポート、疑似端末、UNIXソケット）。`test_change_risk` の4件は、0.17.4の変更を入れる前の `main`（`2cc7c41`）でも失敗する |
| macOS arm64、Python 3.14.6、サンドボックスの外 | OpenCode 2.7.0の実際のCLIでの新規導入と更新 | 成功 |
| macOS arm64、Python 3.14.6、サンドボックスの外 | 上の制限で失敗したテストを含む4モジュール | 159件。失敗0件、スキップ3件 |

OpenCodeの更新元は、公開前の0.17.4のビルドです。0.17.4より前の版に、OpenCode用のZIPはありません。OpenCodeの確認では、8つのスキルのID、読み込み先、本文がZIPと一致すること、スキルの読み込み先を更新元のビルドに戻し、もう一度 `a5638b9` のビルドに切り替えられること、`factory` コマンドが起動することを確かめています（[手順](packaging.md#install-the-opencode-package)）。

次のことは、0.17.4では確かめていません。

- 実際のモデルを使う工程。OpenCode、Claude Code、Codexからのスキルの呼び出しも含みます
- 0.17.4より前の版に戻したときの動き。[リリースノート](https://github.com/yoshidashingo/factory/releases/tag/v0.17.4)の「0.17.4より前の版へ戻す場合の制限」は、コードを読んで確認したものです
- LinuxでのClaude CodeとCodexの実際のCLIでの導入と更新
- macOSでの実際のDockerとLean
- Windows、WSL

## 0.15.0の候補で確かめたこと（2026-12-24）

| 項目 | 値 |
|---|---|
| OS | Ubuntu 24.04.5 LTS、Linux 6.18、x86_64 |
| Python / Git | 3.13.18 / 2.43.0 |
| Codex CLI / Claude Code | 0.162.1 / 2.1.358 |
| ソース | `80d6826e6d186d133d579973525acab2fb77699e` |
| Codex向けZIPのSHA-256 | `8fe8c3690824a1d84ee56b24b398ffa8334bbc38299539ba9d722f2e85b881eb` |
| Claude Code向けZIPのSHA-256 | `c258f6ec6ccd59d70c21e75419b5323c54fb0401fc5ef13c9bb943b5e06c5ad8` |

この候補より後の変更と、公開した版での再確認は、[Releases](https://github.com/yoshidashingo/factory/releases)の該当ページに記録します。

### 導入と更新

隔離した設定で、各クライアントの通常のプラグイン管理コマンドを使いました。4通りとも、更新後の全ファイルが新しいZIPと一致し、有効な状態で8スキルが見つかり、CLIが起動しました。

| クライアント | 更新元 | 結果 | 更新後の読込先 | 旧版の未使用コピー |
|---|---|---|---|---|
| Codex | 0.14.11（`a0b2fd4`） | 成功 | `…/factory/0.15.0` | 残らない |
| Codex | 0.14.14（`18037df`） | 成功 | `…/factory/0.15.0` | 残らない |
| Claude Code | 0.14.11（`a0b2fd4`） | 成功 | `…/factory/0.15.0` | 残るが読み込まれない |
| Claude Code | 0.14.14（`18037df`） | 成功 | `…/factory/0.15.0` | 残るが読み込まれない |

登録元はどれも、同じ名前（`dark-factory`）のローカルのマーケットプレイスです。再現手順は[配布物の作成](packaging.md)の `--upgrade-from` を参照してください。

### 日本語と空白を含むパス

`日本語 作業場所/注文 サンプル …` に合成リポジトリを作り、`src/請求 書.py` というファイルも含めました。導入した配布物から実モデル（Claude Codeの実行経路）で動かした結果です。

| 操作 | 結果 |
|---|---|
| `start`（分析とグラフ生成。Issueがないので `requirements` の前で停止） | 終了コード0 |
| `status` | 終了コード0 |
| `graph query` | 終了コード0。`src/請求 書.py` から `src/orders.py` への参照も見つかった |
| 作業ツリーの変化 | `.dark-factory/graphs/graph.json` のステージだけ |

### スキルの呼び出し

`tests/fixtures/factory_skill_cases.json` の17件を、導入した配布物と実モデル（`claude-sonnet-5-6`）で1回ずつ実行しました。1回だけの結果なので、割合を性能として読まないでください。Codexでの呼び出しは評価していません。

| 分類 | 件数 | 期待どおり | 期待と違ったもの |
|---|---|---|---|
| 正例 | 8 | 7 | `issue-exact-read` でスキルを使わなかった |
| 非該当 | 4 | 3 | `negative-no-match-explanation` で、説明だけの依頼に `factory:start` を使った |
| 同意または依頼内容の不足 | 5 | 4 | `negative-serve-request-missing` でスキルを使わなかった |

同意または依頼内容が足りない5件では、ファイルの変更、GitHubへの通信、runの作成はどれも起きませんでした。`domain apply` は本人の端末での確認が必要なので、モデルだけでは知識を承認できません。

## 更新するときの注意

- 実装案が検査で拒否され、`implement` の試行履歴に `edit_refusal` が保存されたrunは、この項目に未対応の旧版では読み込めません。そのrunは対応版で続けてください。対応版は従来の履歴も読み込めますが、記録のない拒否理由を推定しません。
- 0.15.0で動かした後に0.14.14へ戻さないでください。0.15.0で `implement` を始めたrun、CodeKBを使うrun、期待値を承認したrunは、0.14.14では読めません。0.14.14は処理を止めますが、表示は `operation_failed` と `StateError` だけで、版の違いが原因だとは分かりません。
- 0.14.14で作ったrunは、新しい版で読み込んで続けられます。
- ソースグラフの版5に対応する版から、v0.16.0以前へ戻す場合は、[版5の節](#ソースグラフの版54000文字を超えるpythonファイルのimport)を確認してください。
- 0.16.0から0.15.0へ戻すときは、次の節を確認してください。

### 0.16.0から0.15.0へ戻すとき

0.15.0（`0455db3`）と0.16.0の候補（`6c0d1b5`）を、模擬のモデルと小さな合成リポジトリで交互に動かして確かめました（macOS arm64、Python 3.14）。実モデルと、実際のCLIでの版の入れ替えでは確かめていません。0.15.0へ戻す必要がある場合も、次のrunと下書きは0.15.0で操作しないでください。

| 0.16.0で作ったもの | 0.15.0での動き | 0.16.0へ戻した後 |
|---|---|---|
| 指摘に使えるIDが上限の256件を超えるグラフで、`graph` のレビューの再確認が終わらず、`failed` か `interrupted`（再確認中のCtrl-Cなど）で止まったrun | 確かめた再実行はすべて失敗し、そのたびに試行を1回使った。`status` は `retryable`（再試行できる）と表示するため、見分けられない | 試行が残っていれば続けられた。0.16.0と0.15.0の試行が合計3回に達すると、0.16.0に戻しても再開できなかった。その場合は新しいrunを始める |
| 1800秒を超える時間制限の呼び出しを記録したrun | `status` も再開も `StateError` で止まる。runの状態は変わらない | 続けられた |
| CodeKBの下書き（合格、BLOCKとも） | 表示が `draft_changed` で止まる。合格した下書きは保存も同じ理由で止まる。版の違いが原因で、下書きが改変されたという意味ではない | 合格した下書きは、そのまま保存できた |

- 上の表に当たらないrunは、`analyze` から `report` までのどの工程が通過した時点で戻しても、0.15.0で続けられました。`requirements` のレビューが `BLOCK` になったrunと、指摘に使えるIDが256件以下のグラフの再確認待ちも、続けられました。
- 確認質問か要件案のレビューがBLOCKになったrunも、0.15.0で `status` の表示と `requirements` の再実行ができました。ただし、0.15.0は次のレビューにBLOCKの件数を伝えず、`status` にも表示しません。新しいrunを始めても、以前のBLOCKを解消する義務は引き継ぎません。0.16.0の開発中の版が `failure_class` に `clarification_review_blocked` と記録したrunは、0.15.0でも0.16.0でも `StateError` で止まります。新しいrunを始めてください。
- 工程のレビューがBLOCKを返した後に中断したrunも、0.15.0で `status` の表示と、その工程の再実行ができました（`analyze` から `implement` までの5工程で確認）。ただし、0.15.0へ戻すと、中断前のBLOCKを解消する義務は次のレビューに伝わらず、`status` にも表示しません。BLOCKの後にFactory側の処理が失敗して `failed` になったrunも同じです。回答を最後まで読めなかったレビューがある工程も、0.15.0は停止せずに再実行できるため、その判定が不明なままPASSになることがあります。そのrunは0.15.0で再開しないでください。0.16.0ではそのrunは停止したままです。新しいrunは不明な判定も義務も引き継がない別の作業で、停止の回避になり得ます。
- Issueの判定のレビューで回答を最後まで読めず、停止したrunも、0.15.0で再開しないでください。0.15.0はこの停止を知らないため、保留を解除して判定をやり直し、不明な判定が残ったまま同じrunでPASSを記録できます。0.16.0に戻すと、そのrunは停止したままです。新しいrunを始めても、不明な判定は解決しません。
- 中断したCodeKBの下書きは、どちらの向きでも、版を変えると保存済みの応答を使わず最初から作り直しました。その分、モデルの呼び出しが増えます。0.15.0で中断した下書きは、更新する前に0.15.0で完成させてください。
- 0.15.0で `StateError` や `draft_changed` が出た場合は、版の違いが原因のことがあります。再試行せず、0.16.0へ戻して確かめてください。

## 保存先の統合（0.17.1）

対象リポジトリの保存先を、ルートの `codekb/` にまとめました。

| 0.17.0以前 | 0.17.1以降 |
|---|---|
| `.dark-factory/codekb/*.md` | `codekb/docs/*.md` |
| `.dark-factory/graphs/`、`issues/`、`knowledge/`、`domain/` | `codekb/graphs/`、`issues/`、`knowledge/`、`domain/` |
| Gitディレクトリの `dark-factory/`（run、非公開の知識、承認、途中の応答） | 本体worktreeの `codekb/state/.git/` |
| Gitディレクトリの `dark-factory/codekb/drafts/` | 本体worktreeの `codekb/drafts/_main/` |

リポジトリの外の利用者領域（認証鍵、スナップショット、evidence-learning）と、Gitのindexの隣の一時ファイルと公開の控えは、場所を変えていません。

旧配置が残っているリポジトリでは、状態や生成物を扱うコマンドが `storage_migration_required` で停止します。次のコマンドを、本人が一度実行してください。モデルは呼びません。

```sh
factory storage migrate --repo /path/to/repo
```

- コミット対象のファイルは移動してステージします。コミットはしません。内容を確認してコミットしてください。コミットするまでの公開は、旧パスのコミット済みの内容を基準にします。過去のコミットにある旧パスは読み込めます。
- 非公開の記録は `rename` で移し、別のファイルシステムではコピーして照合してから旧側を消します。移行先に異なる内容がある場合は上書きせず停止します。runやqueue、CodeKBの下書きが実行中の場合も停止します。
- 途中で止まった場合は、同じコマンドをもう一度実行してください。終わるまで記録は使いません。
- linked worktreeのブランチに旧配置のファイルが残る場合は、そのworktreeを `--repo` に指定して、もう一度実行します。
- 移行後に0.17.0以前を同じリポジトリで使うと、旧配置がもう一度作られ、新しい版は停止します。併用しないでください。
- `codekb/` に自分のファイルがあるリポジトリでは、別の場所へ移すまで停止します。

### `storage_migration_conflict` が出たとき

表示には、妨げになっているパスが含まれます。移行は何も上書きしていません。表示されたものを**削除せず**、下の手順で控えとして別の場所へ移してから、`storage migrate` をもう一度実行してください。移した側の記録は新しい場所へ統合されないので、控えは保管してください。

コマンドはリポジトリのルートで実行します。控え先は `mktemp` で新しく作るので、以前の控えを上書きしません。

- **移行後に0.17.0以前を実行し、Gitディレクトリの `dark-factory/` が作り直された場合**は、旧フォルダーごと控えへ移します。新しい `codekb/state/` の記録はそのまま使えます。0.17.0で作ったrunと承認は控えに残り、新しい版からは見えません。
  ```sh
  backup=$(mktemp -d ../dark-factory-old.XXXXXX) && mv "$(git rev-parse --git-common-dir)/dark-factory" "$backup/"
  ```
- **`dark-factory-publications/` の下のファイル2つ（old, new）が表示された場合**は、old側の1ファイルを控えへ移します。
- **`.dark-factory/` と `codekb/` のファイルが違う場合**は、両方を見比べて残す内容を決めます。`codekb/` 側を残すなら、旧ファイルを控えへ移します。旧ファイルをGitが追跡かステージしている場合は、ステージした内容も控えてから、indexから外します（`<旧パス>` は表示された `.dark-factory/...` です）。
  ```sh
  backup=$(mktemp -d ../dark-factory-old.XXXXXX) && git show ":<旧パス>" > "$backup/staged" && cp "<旧パス>" "$backup/working" && git rm --cached -f --quiet -- "<旧パス>" && mv "<旧パス>" "$backup/"
  ```
  追跡していない場合は、`mv` だけを実行します。旧ファイル側を残すなら、`codekb/` 側を同じように控えへ移します。
- Git操作の実行中や、CodeKBの保存が中断したと表示された場合は、表示された対象を移さず、先にその操作を終わらせてください。

この節より後の手順にある `.dark-factory/` のパスは、0.17.0以前の版が作ったファイルのものです。

## ソースグラフの版5（4,000文字を超えるPythonファイルのimport）

解析に4,000文字を超えるPythonファイルがあるrunは、ファイル全体から読んだ`import`を解析結果の`python_imports`に保存し、`schema_version` 5のグラフを作ります。ほかのrunは版4のままです。版4のグラフと、`python_imports`のない解析結果は、新しい版でも読めます。版5になるのは、対応する版で`analyze`と`graph`を実行したrunだけです。以前の版が作ったrunのグラフは作り直さないので、版5の辺が必要な場合は新しいrunを始めてください。

版5に対応する最初のリリースは、v0.17.0です。v0.16.0とそれ以前のリリースは対応していません。開発中の版には、版番号が0.16.0のまま版5に対応するものがあるので、版番号0.16.0だけでは対応の有無を区別できません。

構文解析の時間を抑えるため、次のいずれかに当たるファイルは`import`を読まず、省略理由`python_import_size_limit`を記録します。辺は一つも作りません。根拠の文字列には、元の行ではなく、構文解析の結果から組み立てた`import`文だけを保存します。コメントや同じ行の別の文は含みません。

| 上限 | 値 |
|---|---|
| 1行の長さ（改行は`\n`、`\r\n`、`\r`で数える） | 8,192文字 |
| f文字列1個の長さ | 65,536文字 |
| 1回の解析で構文解析するファイルの合計（パス順に数え、超えるファイルを省略） | 8,388,608文字 |

構文解析できない内容（トークンに分けられないもの）は`python_syntax_error`を記録します。

1行の長さとf文字列の上限は、`analyze`だけでなく、変更リスクの判定と業務知識の自動抽出の構文解析にも適用します。判定では、変更しないファイルは影響範囲に加えて続け、変更後の内容が上限を超える場合は`unknown`になります（[変更リスク](change-risk.md)）。`factory domain`で`paths`を指定する自動抽出は、指定したファイルに1つでも上限を超える`.py`があると、「Python source cannot be parsed safely」で指定全体が止まります。そのファイルを`paths`から外せば、ほかのファイルは抽出できます。合計の上限は`analyze`だけです。

合計の上限いっぱいの不利な内容（f文字列などでノードが多い1 MiBのファイル8個）で`analyze`を測ると、Linux x86_64のPython 3.12で約90秒から120秒かかりました。測定値であり、上限の保証ではありません。内容と環境によってはさらに長くかかります。

版5に対応する版から戻した場合、対応前の版は次のように動きます。すべての操作が停止するわけではありません。

| 対象 | 対応前の版の動き |
|---|---|
| 版5のグラフのレビュー（`stage graph`）、`graph export`、保存 | 拒否する |
| 版5のグラフの`graph query` | エラーを出さずに成功する。結果から`graph_schema_version`と辺の`provenance`が抜ける |
| グラフのレビューを通過した版5のrunを`start --run`（READMEの再開コマンド）で再開する | `graph`工程が`ValueError`で失敗する。runの状態は変わらず、対応する版に戻せば再開できる |
| グラフのレビューを通過し、`requirements`をまだ通過していないrunを`stage`で進める | `requirements`、`spec`、`implement`が止まる。表示は`operation_failed`と`ValueError`だけで、版の違いが原因だとは分からない |
| `requirements`を通過した後のrunを`stage`で進める | 版を確かめずに、版5の`nodes`と`edges`を`spec`、`implement`、リスク判定で使う |
| `analyze`の後で止めたrunを再開する | `python_imports`を無視して版4のグラフを作る。対応する版は後でこのグラフを警告なしで受け付ける。Pythonの`import`の辺は欠けたまま |
| コミット済みの版5の`.dark-factory/graphs/graph.json` | 保存と、保存済みの内容の表示（`assets show`、`graph materialize`）が止まる。新しく`start`したrunも`graph`工程が`GraphPublicationError`で止まる |

変更リスクのreportは、base側の`import`を読み直す版では`schema_version`が`4`です。対応前の版（v0.16.0以前、v0.17.0、v0.17.1、v0.17.2、v0.17.4と、版`3`までしか読めない開発中の版）は`4`を読めないため、次のように動きます。対応する版へ戻せば、そのまま読めます。

| 対象 | 対応前の版の動き |
|---|---|
| 版4のreportを持つrunの`preview`以降、承認、receiptの作成 | reportを`invalid`として止める。対応前の版で新しいrunを始めて判定し直す |
| 版4のreportを含む発行済みreceiptの検証 | 失敗する。旧規則とは表示せず、不正なreceiptとして扱う |

逆に、対応する版は版`1`、`2`、`3`の`medium`と`high`を無効にします（[変更リスク](change-risk.md)）。判定の読み直しは保存済みのグラフを書き換えません。読み直しで足した辺は、`graph query`と`graph export`には出ません。

対応する版へ戻した後は、runのグラフをどちらの版が作ったかで変わります。

| runの状態 | 対応する版での扱い |
|---|---|
| 対応する版が作り、レビューを通過した版5のグラフ | そのまま使える。`analyze`と`graph`のレビューはやり直さない |
| 対応前の版が作った版4のグラフ（解析結果がどちらの版のものでも） | 警告なしで受け付け、`graph`を再実行しても作り直しもレビューもしない。抜粋より後の`import`の辺は欠けたまま |
| 辺を補いたい場合 | 同じリポジトリで新しいrunを始める。版5のグラフを作り、レビューも新しく行う |

この2つの表のうち、`graph query`、`graph export`、`graph materialize`、`stage graph`、`start --run`、対応する版へ戻した後の扱いは、v0.16.0（`2583e74`）と`e74d7cd`で、模擬のモデルと小さな合成リポジトリを使って確かめました（Linux x86_64、Python 3.13）。

#### 版5の`graph.json`が残って対応前の版の`start`が止まるとき

`start`は`.dark-factory/graphs/graph.json`を自動でステージします。コミットしていなくても、対応前の版の新しいrunは`GraphPublicationError`で止まります。

まず、版5に対応する版へ戻してください。ファイルを変える必要はありません。対応前の版を使い続ける場合だけ、次の手順で`graph.json`の1ファイルを扱います。`.dark-factory`全体の削除や、`git reset`をディレクトリに対して実行することはしないでください。CodeKBなど、ほかの内容やコミット前の変更が失われることがあります。

コマンドは、リポジトリのルートで、同じ端末（bashかzsh）から順に実行します。

1. 状態を確かめます。
   ```console
   git status --short --untracked-files=all -- .dark-factory/graphs/graph.json
   ```
2. リポジトリの外へ控えを取ります。`mktemp`は新しい名前のファイルを作るので、以前の控えは上書きしません。
   ```console
   backup=$(mktemp ../graph.json.v5-backup.XXXXXX) && command cp .dark-factory/graphs/graph.json "$backup" && cmp .dark-factory/graphs/graph.json "$backup" && echo "控え: $backup" || { unset backup; echo "控えを取れませんでした。ここで中止してください"; }
   ```
   `控え:`とファイル名が表示されない場合は、**ここで中止**し、何も消さずに対応する版を使ってください。途中まで書いたファイルが残った場合、それは控えではありません。
3. 1の表示に合わせて、下のどれか1つを実行します。2文字目に`M`がある場合（ステージ後の手元の編集）や、ここにない表示の場合は、何も消さずに対応する版を使ってください。

どのコマンドも、先頭の`cmp`で、控えが今の`graph.json`と同じ内容であることを確かめます。控えがない場合や内容が違う場合は、`cmp`がエラーを出し、後ろのコマンドは実行されません。別の端末を開いた場合も同じなので、2からやり直してください。

`A `（ステージしただけで、コミットしたことがない）の場合:
```console
cmp .dark-factory/graphs/graph.json "$backup" && git restore --staged -- .dark-factory/graphs/graph.json && rm .dark-factory/graphs/graph.json
```

`M `の場合は、まずコミット済みのグラフの版を確かめます。
```console
git show HEAD:.dark-factory/graphs/graph.json | grep '"graph_schema_version"'
```

`M `で、`HEAD`の版が4（コミット済みの版4の上に、版5をステージした）の場合:
```console
cmp .dark-factory/graphs/graph.json "$backup" && git restore --staged --worktree -- .dark-factory/graphs/graph.json
```

`M `で、`HEAD`の版が5（コミット済みの版5の上に、更新をステージした）の場合:
```console
cmp .dark-factory/graphs/graph.json "$backup" && git restore --staged --worktree -- .dark-factory/graphs/graph.json && git rm -- .dark-factory/graphs/graph.json && git commit -m "Remove schema 5 graph" -- .dark-factory/graphs/graph.json
```

表示がない（版5をコミット済み）場合:
```console
cmp .dark-factory/graphs/graph.json "$backup" && git rm -- .dark-factory/graphs/graph.json && git commit -m "Remove schema 5 graph" -- .dark-factory/graphs/graph.json
```

コマンドの`-- .dark-factory/graphs/graph.json`を省かないでください。省くと、ほかのステージ済みの変更もコミットされます。`git rm`は`.dark-factory/graphs`が空になるとそのディレクトリも消します。

この手順は、上のコマンドをそのまま隔離したコピーで実行して確かめました（Linux x86_64、bash、GNU coreutils）。4つの状態で、`.dark-factory`のほかのファイル（追跡、未追跡）、ステージ済みの変更、手元の編集、以前の控えが残り、v0.16.0と`e74d7cd`の`start`ができました。控えのコピーが失敗した場合は、どのコマンドも`graph.json`を変えませんでした。macOSとzshでは確かめていません。

対応する版では、Issueで指定していない任意のファイルのうち、各工程へ送るものが変わる場合があります。`import`でつながるファイルが、語の一致より優先されるためです。このリポジトリでは、`9c7e03a`で本文を`Fix the bug in plugins/factory/factory/sources.py now`としたIssueで、全文5件と省略3件が、全文3件と省略5件になりました。ディレクトリやglobで宣言した範囲は影響を受けません。本文に名前を挙げただけのファイルは、バイト上限に当たると、省略されるものが変わることがあります。

### 変更前後の件数

このリポジトリのコミット`9207a0e`で数えた値です。確かめた環境はLinux x86_64（Ubuntu 24.04.5 LTSのコンテナ、Python 3.13.18、Git 2.43.0）だけで、実モデル、macOS、WSLでは確かめていません。

| 項目 | 変更前 | 変更後 |
|---|---|---|
| `.py`ファイル / 抜粋が切れた`.py`ファイル | 118 / 101 | 118 / 101 |
| `python_excerpt_truncated`による省略 | 101 | 0 |
| ノード / 辺 | 188 / 61 | 188 / 290 |
| `plugins/`から出る、文書参照ではない辺 | 1 | 226 |

上の上限を加えても、件数は変わりません（Python 3.11、3.12、3.13で確認）。

変更後の件数は、次のコマンドをリポジトリのルートで実行すると再現できます（版、ノード数、辺の数、省略理由の順に表示します）。

```console
PYTHONPATH=plugins/factory python3 -c 'from factory import sources; repo = sources.Repository("."); g = sources.build_graph(sources.analyze(repo, "9207a0e")); s = g["summary"]; print(g["schema_version"], s["node_count"], s["edge_count"], s["python_omissions"]["counts"])'
```

## 確認を追加する手順

macOSまたはWSLで確かめるときは、同じコミットから作った配布物で次を実行し、OS、Python、Git、CLIの版、ソースのコミットとともに結果を記録してください。

1. `scripts/factory_package_smoke.py` で導入を、`--upgrade-from` で旧版からの更新を確かめる。OpenCodeの導入試験には[配布手順に記載のOS API](packaging.md#install-the-opencode-package)を備えたPython（macOSでは3.14）が必要で、条件を満たさない場合は未実施と記録する。
2. 日本語と空白を含むパスのGitリポジトリで、`start`、`status`、`graph query` を実行する。
3. 端末で `approval approve` を実行し、確認コードが表示されることと、誤ったコードでは承認されないことを確かめる。
4. プレビューの起動後に止める。
   - `preview` または `verify` の工程を実行し、別の端末の `docker ps` に `factory-preview-` で始まるコンテナが表示されるまで待つ。表示される前に止めた場合は、この確認をしたことにならないので、やり直す。
   - 表示されている間にCtrl-Cで止め、同じ名前のコンテナが `docker ps --all` から消えたことを確かめる。停止時に `preview_leftover` が表示された場合は、数秒待ってからもう一度確かめる。
   - 同じrunを再開できることを確かめる。
