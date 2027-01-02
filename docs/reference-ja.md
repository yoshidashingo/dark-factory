# リファレンス

[English](reference.md) • 日本語

コマンド、停止コード、事前診断とレシピ検査のツール、`regression_paths` に書くファイル、プラグインの導入の補足、Factoryが書き込む場所、コードの場所をまとめています。使い方は[README](../README-ja.md)を参照してください。

## コマンド一覧

`python3 plugins/factory/launcher/factory <コマンド> --help` で引数を確認できます。 `start`、`stage`、`issue`、`queue add` は、`requirements`、`spec`、`implement` の `BLOCK` を既定で自動で直します。1つの工程で最大3回の試行があり、各回で作業役とレビュー役が別々にモデルへリクエストを送り、それまでにレビューが `BLOCK` にしていた場合は、3回目の前に[前提の確認](runtime-controls.md#premise-check)を1回送ります。`--no-auto-repair` で止められるのは自動の修正だけで、前提の確認は止まりません（[自動の修正](runtime-controls.md#automatic-repair)）。

| コマンド | すること |
| --- | --- |
| `workflow` | 工程とゲートの定義を表示する |
| `start` | runを作成または再開して、指定の工程まで進める |
| `scaffold` | コードがないリポジトリの初期ファイルを一覧にし、人が確認すると作る（[手順](../README-ja.md#空のプロジェクトから始める)） |
| `stage` | 1つの工程だけを実行する |
| `issue` / `issue-release` | runにIssueを結び付ける / Issueの保留を解除する |
| `status` | runの状態を表示する |
| `clarify` | 要件の質問を表示し、回答する |
| `approval` / `expectations` | 人の承認 / 実装前の期待値の固定 |
| `requirement-evidence` | `BLOCK` になった試行の要件案を読む |
| `review-notes` | 各工程が `BLOCK` になった理由、その試行を実行した Factory の版、次の試行で変わったこと、レビューのメモを読む |
| `serve` | 検証済みのプレビューを開く |
| `graph` | ソースグラフの検索、書き出し、公開 |
| `codekb` | CodeKBの下書き、表示、保存、鮮度の確認、検査 |
| `domain` | ドメイン知識の管理とIssueの分割案 |
| `queue` | 複数のIssueを順に処理する |
| `assets` | コミットしたメタデータの参照と公開 |
| `storage` | 以前の保存先からの移行 |
| `interventions` / `retrospective` / `improvement` | 人の操作の記録、振り返り、改善候補 |
| `delivery` | 受け渡しの受領記録と、合格したrunをPull Requestにする `pr-create`（[条件](delivery.md#publish-a-passed-run-as-a-pull-request)）、そのCIとレビューを読む `pr-status`（[判定](delivery.md#follow-up-the-pull-request)） |
| `self-host` | 自己ホスト用runnerの確認 |

`start`、`stage`、`queue add` は、runを作るときに `--workspace` を指定できます。そのrunの `implement` の作業役は、固定コミットの追加のファイルと、指定した文字列がある場所を要求でき、受け取った内容もモデルに送られます（[追加のファイルの読み取り](runtime-controls.md#reading-more-files)）。recipeがあれば、変更案には、変更リスクの帯にかかわらず、レビューの前に `static` の検査を、ネットワークのないローカルのコンテナで実行し、失敗した検査の出力の一部をその作業役に送ります（[レビュー前の静的検査](runtime-controls.md#static-checks-before-review)）。これにはDockerとrecipeのイメージが必要です。既定ではオフで、runの間は変わりません。保存済みのrunには後から付けられず、self-hostのgrantとも併用できません。

`start`、`stage`、`queue add` は、runを作るときに `--review-advisories` も指定できます。そのrunの `requirements`、`spec`、`implement` のレビュー役は、不合格の理由にしない指摘を分けて挙げ、`review-notes` がそれを表示します（[レビューのメモ](runtime-controls.md#review-advisories)）。初期状態は無効で、runの終わりまで変わりません。保存済みのrunには追加できず、self-host grantとは併用できません。

## エラーと停止理由の一覧

主なコードを載せています。コマンドのエラーは `reason_code` か `error`、runの停止は `status` の `stop_gate.reason` に出ます。出力に `next_action` があれば、それに従ってください。

| コード | 意味と対処 |
| --- | --- |
| `storage_migration_required` | 0.17.0以前の保存先がある。`factory storage migrate --repo <アプリ>` を実行する |
| `snapshot_capacity_exceeded` | 追跡ファイルが2,000個か16 MiBを超えた。減らしてから新しいrunを始める（[検査する時期](#対象コミットの容量の検査)、[#164](https://github.com/yoshidashingo/factory/issues/164)） |
| `sensitive_path` | 名前か内容が認証情報の検査に当たるファイルがコミットされている。内容で当たったファイルは、最初に一致した行と列が、コマンドのエラーの `sensitive_locations` に出る。一致した文字列は出ない（[対処方法](runtime-controls.md#files-that-stop-source-analysis)） |
| `initial_commit_required` | リポジトリにコミットが1つもない。最初のコミットを作る |
| `unborn_branch` | ほかのブランチや履歴にはコミットがあるが、現在のブランチにはない。コミットのあるブランチに切り替えるか、最初のコミットを作る |
| `asset_publication_failed` | 主な原因は3つある。`codekb/graphs/graph.json` をステージから外したまま残した、手で変更した、`codekb/` を `.gitignore` に入れた。`.gitignore` に入れた場合は、先に外す。Factoryが作ったままの内容を残すなら、`git add codekb/graphs` のあとコミットする。残さないなら `git add codekb/graphs && git restore --staged --worktree codekb/graphs` で最後のコミットの状態に戻す。そのあと工程を再実行する |
| `unsupported_platform` | macOS、Linux、WSL以外で実行した |
| `agent_runtime_unavailable` | モデルのCLIを使えない。版、サインイン、接続を確認する（[#155](https://github.com/yoshidashingo/factory/issues/155)） |
| `repository_test_required` | リポジトリがテストコマンドを宣言しているのに、レシピが実行も免除もしていません。[リポジトリのテスト](runtime-controls.md#repository-tests-and-sandbox-limits)（英語）を参照してください |
| `repository_test_baseline_failed` / `repository_test_unavailable` | 変更前の基点でテストが失敗します / テストを実行できません |
| `recipe_required` / `recipe_invalid` | レシピがない、または受け付けられない。`recipe_error` を確認して直す。新しい `start` では `reason_code` が `run_not_created`、`next_action` が `correct_recipe_then_retry_start` になる |
| `issue_scope_incomplete` | Issueで宣言した範囲のファイルを渡しきれない。宣言を直すか、Issueを分ける |
| `review_blocked` / `spec_review_blocked` | レビューが不合格。原因を直してから[工程を再実行](../README-ja.md#block-のあとに再実行する)する |
| `clarification_required` | 質問に回答する |
| `operator_approval_required` / `change_risk_approval_required` | 人の承認が必要 |
| `change_risk_coverage_unresolved` | 影響範囲を解析しきれない。承認では越えられないので、原因を直して新しいrunを始める |
| `stage_running` / `stage_lease_expired` | 実行中、または実行していたプロセスが止まった。終了を確認してから再実行する |
| `repository_has_code` / `plan_changed` | `scaffold` は、コードがないリポジトリでだけ使える。`plan_changed` は、確認中にリポジトリが変わったので、もう一度実行する |
| `human_confirmation_required` | `scaffold --apply`、`codekb save`、`domain apply`、`interventions`、`improvement` は本人が対話できる端末で実行する。`delivery pr-create` と `--create-pr` は `reason_code` でこの値を返す。`approval`、`expectations`、`clarify answer`、`issue-release`、`queue abandon` では、`error` が `operation_failed`、`error_type` が `HumanConfirmationError` になる |

`codekb` のコマンドの `reason_code`:

| コード | 意味と対処 |
| --- | --- |
| `model_timeout` | 1回の呼び出しが時間切れ。`--agent-timeout` を延ばして同じコマンドを実行する |
| `time_limit_reached` | `--max-minutes` に達した。`stopped` の行の指示に従う |
| `source_changed` / `store_changed` | 下書きのあとでソースか保存済み文書が変わった。下書きを作り直す |
| `draft_already_running` | 同じ下書きがほかで実行中 |
| `review_unread` | レビューの判定を確認できない。[停止を回避しない](codekb.md#作成とレビュー) |
| `save_interrupted` | 保存が途中で止まった（[復旧手順](codekb.md#保存の仕組み)） |
| `uncommitted_deletion` | 9文書の削除がステージされたまま。コミットするか戻す |
| `private_storage_unsafe` | 非公開フォルダーの権限やリンクが不正。権限を直す |

## `status.acceptance_mapping` の読み方

各要件をどのテストで確かめるかが分かります。

| 状態 | 意味 |
| --- | --- |
| `approved` | 承認済み |
| `proposed` | 仕様が `BLOCK` になった未承認の案 |
| `unevaluated` | レシピがないなどの理由で未評価 |
| `unavailable` | 表示不可。理由は `reason` を参照 |

## `stages.implement.diagnostic` の読み方

`implement` が止まった原因のうち、次の2つは `status` の `stages.implement.diagnostic` で分かります。出るのは、最後の試行の分だけです。ほかの原因で止まったときと、レビュアーが条件のIDを示さなかったときは出ません。

| `kind` | 出るとき | 読み方 |
| --- | --- | --- |
| `requirement_mismatch` | レビュアーが、変更案が承認済みの受け入れ条件に合わないと判定した | `targets` に、合わなかった条件のIDと要件のIDが出る。`position` は `acceptance_mapping.requirements` の何番目かを表す（1から数える）。`failed_checks` は、失敗した検査のID。空なら、不合格にしたのはレビュアーだけ |
| `edit_rejected` | 変更案が、ファイルに当てる前の検査で拒否され、`stop_gate.failure_class` が `edit_rejected` になった。`.github/` や `CLAUDE.md` のように変更できないパス（`control_path`）、`.env` のような認証情報のパス（`sensitive_path`）、認証情報の形式に一致する内容（`unknown` か `sensitive_path`）で拒否されたときは出ない | `check` に規則の名前が出る。`duplicate_full_path` で `positions` が `[1, 3]` なら、変更案の1番目と3番目が、同じファイルの全体を置き換えるか削除しようとしている |

変更案の中身とパスは出ません。詳しくは[レビューの再試行](runtime-controls.md#retry-reviews)を参照してください。

`implement` のレビューが `BLOCK` になると、次の作業役には、不合格の変更案を出発点にして、指摘に関係しない部分を残すように指示します。この指示を出すのは、レビューの指摘が保存されていて、変更案のファイルが1つ以上作業役に示される場合だけです。名前だけが示されるファイル（大きすぎる、認証情報に似た内容がある、内容が渡されていない）は、固定コミットのファイルから書き直すように指示します。レビューの `BLOCK` が二度目以降は、代わりに進め方の前提を見直すように指示します。

## 事前診断とレシピ検査のツール

`factory_doctor.py`（事前診断）と `factory_recipe_check.py`（レシピ検査）は、次の場所にあります。

| Factoryの入手方法 | 2本の場所 |
| --- | --- |
| リポジトリをclone | `scripts/` |
| 0.17.4以降の配布ZIPを展開（Codex用、Claude Code用、OpenCode用） | 展開先の `scripts/`。導入したあとは `plugins/factory/scripts/` のコピーも使える |
| GitHubのリポジトリを登録してプラグインを導入 | 入っていない。cloneしたリポジトリの `scripts/` を使う |

配布ZIPには、`scripts/` のほかのツールと `examples/` は入っていません。使い方は[運用コマンド](operator-tools.md)を参照してください。

レシピ検査は、合格なら `accepted` に `true`、不合格なら `false` を出し、`errors` に次の値を出します。コミットの容量は、ほかの誤りがないときだけ調べます。`recipe_too_large` か `invalid_recipe_json` のときは `missing_required_categories` も出ます。先にファイルの大きさかJSONの構文を直してください。

| 値 | 意味と対処 |
| --- | --- |
| `invalid_path_or_recipe_location` | 次のどれか。アプリのパスかレシピのパスが正しくない、アプリのリポジトリにコミットが1つもない、レシピがアプリのリポジトリの中にある、レシピがシンボリックリンクである |
| `recipe_unreadable` / `recipe_too_large` | レシピを読めない / 64 KiBを超えている |
| `invalid_recipe_json` | JSONの構文が正しくない、または同じキーが2回ある |
| `missing_required_categories` | `static`、`acceptance`、`red_team` のうち、`missing_categories` に出た種類の検査がない |
| `duplicate_check_ids` | 同じIDの検査が2つ以上ある |
| `invalid_recipe` | 項目の値が正しくない。`recipe_error` に出た項目を直す |
| `snapshot_capacity_exceeded` | 現在のコミットが、2,000ファイルか合計16 MiBを超えた。追跡ファイルを減らしてコミットする |
| `snapshot_capacity_unavailable` | シンボリックリンクかサブモジュールがコミットされている、またはGitの読み取りに失敗した |

### 対象コミットの容量の検査

レシピを指定したとき、次のコマンドは、モデルを呼び出す前に、対象コミットのファイル数と合計サイズを検査します。

| コマンド | 検査するとき | 検査するコミット |
| --- | --- | --- |
| `factory start` | レシピを指定したとき | 新しいrunは開始時のコミット。`--run` で再開するときは、runに保存されたコミット |
| `factory issue` | レシピと、`--through` の `preview` 以降の工程を指定したとき。`--through spec` では検査しない | runに保存されたコミット |

`factory_recipe_check.py` が調べるのは、現在のコミット（`HEAD`）です。runを再開する前に使うときは、出力の `revision` が、runのコミットと同じかを確かめてください。変更案を加えたあとのファイル数とサイズは、`preview` でもう一度検査します（[詳細](runtime-controls.md#preview-snapshot-capacity)）。

## `regression_paths` に書くファイル

変更リスクが `low` になる変更を除き、変更が影響するファイルを、`acceptance` の検査の `regression_paths` にすべて書きます。1つでも足りないと、runはプレビューの前で止まります。CLIのエラーには、足りないファイルの名前が出ません。`status` の `change_risk.affected_paths` で確かめてください。表示は32個までです。影響するファイルが33個から256個のときは、残りの数が `affected_paths_omitted` に正しく出ます。257個以上のときは、実際より小さい数が出ます。影響しないファイルを余分に書いても、runは止まりません。

| リポジトリと変更案の状態 | 書くファイル |
| --- | --- |
| すべてのファイルがPythonか文書で、下の関数を呼び出していない | 変更するファイルと、それを直接または間接に使うファイル |
| Python、文書、データや設定のファイル（`.json`、`.toml`、`.yaml`、`.gitignore` など）のどれでもないファイルが1つでもある。または、Pythonでも文書でもないファイルを作るか変更する | 文書を除くすべてのファイル |
| Pythonのコードが `eval`、`exec`、`importlib.import_module` などを呼び出す（モジュールを読み込まない呼び出しも含む。[検出範囲](change-risk.md#動的importの検出範囲)） | 文書を除くすべてのファイル |

**メディアファイル**（下の「読めないファイル」で通るもの）は、書く必要がありません。

**文書**は、名前が `.md`、`.markdown`、`.rst`、`.adoc`、`.txt` で終わるファイルです。`requirements` で始まる `.txt` と `CMakeLists.txt` は除きます。`LICENSE`、`package.json`、`.gitignore` は文書ではありません。

**書けないファイル**があります。上の表で書く必要があるのに書けないファイルがコミットされていると、コードの変更はプレビューの前で止まります。

- パスに `*`、`?`、`[`、`]` を含むファイル。Next.jsの `[slug]` のようなフォルダーの中のファイルも含みます。
- `.env.example`、`.env.sample`、`.env.template`。これらはコミットから外してください。

**上限**は、1つの検査に64個、レシピ全体で512個です。64個を超える分は、別の `acceptance` の検査に書きます。

### 一覧が正しくても止まるファイル

次のファイルがコミットされていると、`regression_paths` を正しく書いても、コードの変更はプレビューまで進めません。

| ファイル | 起きること |
| --- | --- |
| シンボリックリンク（`CLAUDE.md` から `AGENTS.md` へのリンクなど）、サブモジュール | レシピを使うrunが `BranchError` で止まる。レシピ検査では `snapshot_capacity_unavailable` になる |
| 文書とメディアファイル以外で、バイナリ（`.so`、`.zip`、`.sqlite` など）、UTF-8でないファイル（Shift_JISのCSVなど）、1 MiBを超えるファイル（大きい `package-lock.json` など） | 変更リスクが `unknown` になる |
| 解析できないPythonファイル（構文エラーがある、先頭にBOMがある、存在しないモジュールを相対importしているなど） | 変更リスクが `unknown` になる |
| 4,000文字を超える、文書以外のファイルが65個以上 | 変更リスクが `unknown` になる |

`unknown` は、承認しても先へ進めません。`status` の `change_risk.omissions` に、理由、件数、ファイル名（理由ごとに12個まで）が出ます。

### 読めないファイル（画像、フォント、PDFなど）

画像、フォント、PDF、音声、動画は、中身をモデルに渡しません。コミットされていても、ほかのファイルの変更は止まりません。`status` の `stages.analyze.unread_media` に、件数と名前（12個まで）が出ます。

- **対象の拡張子**: `.png`、`.jpg`、`.jpeg`、`.gif`、`.webp`、`.avif`、`.ico`、`.bmp`、`.tif`、`.tiff`、`.woff`、`.woff2`、`.ttf`、`.otf`、`.pdf`、`.mp3`、`.mp4`、`.webm`、`.ogg`、`.wav`
- **中身の確認**: 先頭のバイトが拡張子と合わないファイル、末尾にZIPの構造があるファイルは、対象外です。NULを含まないファイルも対象外です。そのうちUTF-8として読めるもの（文字だけのPDFや `.svg` など）は文章として扱い、**中身はモデルに渡り**、書く必要のあるファイルにも含まれます（1 MiBを超える場合は、変更リスクが `unknown` になります）。読めないものは `unknown` になります。画像とコードの両方として成り立つように作ったファイルは、Python以外の言語では見分けません。
- **大きさ**: これらの拡張子のファイルを読むのは、合計16 MiBまでです。超えた分は、1 MiB超またはバイナリとして扱います。
- **置き換えと削除**: 変更案がこれらのファイルを書き換えるか削除すると、変更リスクは `unknown` になります。モデルが中身を見ていないためです。
- **Issueの指定**: Issueがこれらを含むフォルダーを変更対象に指定すると、`requirements` は `issue_scope_incomplete` で止まります。指定をコードのあるファイルやフォルダーに絞ってください。

## プラグインの導入と更新の補足

インストールと更新のコマンドは[README](../README-ja.md#claude-codeやcodexから使う)にあります。

Claude Codeの更新コマンドは、版番号が変わったときだけプラグインを入れ替えます。版番号が同じまま `main` に入った変更を取り込むには、まず `claude plugin marketplace update factory` を実行し、次に `claude plugin uninstall factory@factory --scope user` を実行してから、`claude plugin install` のコマンドをもう一度実行します。

**ローカルのフォルダーから切り替える場合:** 先に `claude plugin marketplace remove factory`（プラグインもアンインストールされます）または `codex plugin marketplace remove factory` で以前の登録を削除してから（0.17.x以前で登録した場合の名前は `dark-factory` です）、インストールのコマンドを実行します。

**ローカルのcloneや、展開したリリースZIPを使う場合:** そのフォルダーで、URLの代わりに `"$PWD"` を指定してインストールすることもできます。ZIPは、使うクライアント用のもの（`-claude-code.zip` または `-codex.zip`）を選びます。OpenCode用のZIP（`-opencode.zip`）は導入方法が違います（[README](../README-ja.md#opencode)）。更新するときは、先にフォルダーを新しくしてから（`git pull`、または中身を新しいZIPのものに置き換える）、更新コマンドを実行します。Codexで実行するのは `codex plugin add factory@factory` だけです。

**前の版に戻す場合:** 0.17.4で変更案が拒否され、`failure_class` に `edit_rejected` が記録されたrunは、0.17.2以前の版では読み込めません。そのrunは0.17.4で終えてください（[更新するときの注意](compatibility.md#更新するときの注意)）。

## Factoryが書き込む場所

| 既定の場所 | 内容 |
| --- | --- |
| アプリの `codekb/`（`docs/`、`graphs/`、`issues/`、`knowledge/`、`domain/`） | CodeKBの文書と、承認済みのグラフ、Issue、知識のメタデータ。ステージまで行い、コミットやpushはしない |
| アプリの本体worktreeの `codekb/state/.git/` | runの履歴とレポート（`runs/<RUN_ID>/`）、承認などの非公開の記録。Gitの管理外 |
| アプリの本体worktreeの `codekb/drafts/` | CodeKBの下書き。Gitの管理外 |
| `~/.local/state/dark-factory/snapshots`（Linux）、`~/Library/Application Support/dark-factory/snapshots`（macOS） | プレビュー用のコードのコピー |
| `~/.config/dark-factory/runtime-auth.key` | プレビューの記録を保護する鍵 |

`codekb/` のコミット対象をコミットすると、リポジトリを読める人は誰でも内容を見られます。コミットする前に確認してください。コミットしたメタデータは参照用で、runの承認には使えません。次のコマンドで検索できます。

```sh
python3 plugins/factory/launcher/factory assets show --repo /path/to/application --term src
```

0.17.0以前の保存先（`.dark-factory/` と Gitディレクトリの `dark-factory/`）があるリポジトリでは、最初に一度 `factory storage migrate --repo /path/to/application` を実行してください。`git clean -fdx` は非公開の記録を削除します。詳しくは[互換性](compatibility.md#保存先の統合0171)を参照してください。

## コードの場所

| 場所 | 内容 |
| --- | --- |
| [`plugins/factory/factory/`](../plugins/factory/factory) | 本体のPythonパッケージ |
| [`plugins/factory/launcher/factory`](../plugins/factory/launcher/factory) | コマンドラインの入口 |
| [`plugins/factory/skills/`](../plugins/factory/skills) | Claude CodeとCodexから使うスキル。OpenCode用スキルの生成元 |
| [`scripts/`](../scripts) | 事前診断、レシピ確認、配布物の作成などの補助ツール |
| [`tests/`](../tests) | テスト |
| [`formal/`](../formal) | Leanのモデルと証明 |
| [`examples/`](../examples) | レシピの例 |
| [`docs/`](../docs) | ガイド |

コードを読み始めるなら、次のファイルが手がかりになります（いずれも `plugins/factory/factory/` にあります）。

| 知りたいこと | ファイル |
| --- | --- |
| コマンドと引数 | [`cli.py`](../plugins/factory/factory/cli.py) |
| 工程とゲートの進み方 | [`workflow.py`](../plugins/factory/factory/workflow.py) |
| runの状態の保存 | [`state.py`](../plugins/factory/factory/state.py) |
| モデルの呼び出し | [`agents.py`](../plugins/factory/factory/agents.py) |
| ソースの読み取りとグラフ | [`sources.py`](../plugins/factory/factory/sources.py)、[`knowledge.py`](../plugins/factory/factory/knowledge.py) |
| 変更リスクの判定 | [`risk.py`](../plugins/factory/factory/risk.py) |
| レビュー用ブランチの作成 | [`branch.py`](../plugins/factory/factory/branch.py) |
| Dockerでのプレビュー | [`preview.py`](../plugins/factory/factory/preview.py) |
