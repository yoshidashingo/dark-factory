# dark-factory

dark-factoryは、チケットを起点に、既存システムの調査、要求と仕様の整理、実装、独立レビュー、ローカル検証までを進めるAIソフトウェアファクトリーの実装プロジェクトです。現在は固定したGitコミットに含まれるファイルをnodeとし、Python import、Markdownリンク、限定した`[[path]]`形式のwiki linkから根拠付きedgeを作るsource graphを実装しています。業務ルールやサービス全体の知識を長期保存するナレッジグラフ、各種開発サービスとの連携は今後の目標です。

## 現在の実装

v0.11.0では、Codex pluginとローカルCLIによる、承認ゲート付きの開発フローを提供します。実装済みのフローは `analyze`、`graph`、`requirements`、`spec`、`implement`、`preview`、`verify`、`report` の8段階です。各段階の成果物は別のレビューで確認し、拒否または必須検査の失敗があれば後続段階を止めます。

既存ソースの調査は開始時に固定したGitコミットから行い、Python import、Markdownリンク、対応するwiki linkから得た関係をsource graphに記録します。provenanceの許可済みmethod/classificationは `python-import`/`INFERRED`、`markdown-link`/`EXTRACTED`、`markdown-directory-index`/`INFERRED`、`markdown-wiki-path`/`EXTRACTED`、`markdown-wiki-resolution`/`INFERRED` です。拡張子付きの相対pathがlink元からのpathとして一致した場合は `EXTRACTED`、拡張子なしpathまたは直接一致しないbare filenameが一意に解決した場合は `INFERRED` とします。解決できない名前や複数候補に当たる名前からはedgeを作りません。対応するsyntaxは `[[path]]`、`[[path|alias]]`、`[[path#fragment]]` に限り、aliasとfragmentはファイル全体に対応付け、見出し単位のnodeは作りません。GitHub issueは指定されたissueの読み取りに限り、作成、更新、コメント、closeは行いません。生成した変更は固定した元コミットからローカルのレビュー用branchにまとめ、対象の作業ツリーとindexを変更しません。

`analyze` の独立レビューでは、固定したGitコミットから通常は最大8ファイル、Scoped runではgrantが指定した正確なpath集合を対象にします。モデルへ渡すソース情報のJSONシリアライズ後サイズには256,000バイトの上限があります。上限に収まるファイルは本文全体を渡します。収まらないファイルは途中で切らず、メタデータと全文の省略理由を渡します。Scoped runのscope metadataも保持します。

モデルへ段階データを送る `start`、`stage`、再開用の `issue --through` では、`--allow-model-data` による明示的な許可が必要です。issueをbindするだけの`issue`はこの許可を必要とせず、model requestも行いません。送信するのは各段階に必要な範囲のデータです。通常の `requirements`／`implement` では、選択した固定コミットのソース本文全体を作業者と独立レビューに渡し、予算超過で省略するファイルには理由を付けます。プレビューには対象リポジトリの外に置いたoperator recipeを使います。trusted local Docker上でrecipeのイメージを検査して実際のimage IDを固定し、レビュー済みsnapshotだけをread-onlyでマウントしたネットワークなしのcontainerを起動します。

preview stageはrecipeによる検査の間だけcontainerを起動し、検査後に停止・削除します。`serve`は同じ検証済みsnapshotを使うreview previewをforegroundで提供します。そのloopback URLは`serve`コマンドの実行中だけ利用できます。このリリースはローカルでの実装と検証を対象とし、外部のレビュー環境へのdeployやCI/CD接続は提供しません。受け入れ検証の記録は[docs/verification.md](docs/verification.md)、条件の一覧は[docs/acceptance.md](docs/acceptance.md)を参照してください。

## 必要な環境

- Python 3.11以降、Git、GitHub issueを読む場合は認証済みの `gh`
- Codex CLI。検証した版は `0.162.1` です。
- previewとserveには、operatorが信頼するローカルDocker Engine（Linux containers）と、recipeが指定するローカルイメージが必要です。イメージにはpreview用のPython 3を含めてください。
- Leanは任意です。検証pilotで使ったLean 4.31.0と対象範囲は[docs/lean.md](docs/lean.md)を参照してください。

## Codex pluginの導入

ローカルcheckoutまたは展開済みの配布ZIPをmarketplaceとして登録し、pluginを有効にします。

```sh
codex plugin marketplace add /path/to/dark-factory
codex plugin add factory@dark-factory
```

開発者はsource checkoutのrootから次のコマンドで配布ZIPを作成できます。このbuild commandはsource tree用で、配布ZIPを使うだけの利用者は実行不要です。

```sh
python3 scripts/package_factory.py
```

出力先は `dist/factory-0.11.0.zip` です。利用者はZIPを展開し、そのディレクトリをmarketplaceとして登録します。導入確認の結果は[F01](docs/verification.md#機能別の結果)に記録します。

pluginは `factory:start`、`factory:stage`、`factory:issue`、`factory:status`、`factory:graph`、`factory:serve` のnative skillsを公開します。

## CLIの使い方

checkout内のCLIを直接使う場合は次のように実行します。

```sh
python3 plugins/factory/bin/factory --help
```

issueなしで開始すると、固定コミットの解析とgraph作成・reviewを行い、issueが必要な`requirements`の直前で停止します。`--through analyze`を指定すればgraphより前で止められます。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --allow-model-data
```

出力されたrun IDにissueだけをbindする操作は、GitHubからのissue読み取りとローカルstate更新を行います。`--through`を指定しないこの操作ではモデル呼び出しをしません。後続の実行は `start --repo ... --run RUN_ID --recipe ... --allow-model-data` で再開できます。

```sh
python3 plugins/factory/bin/factory issue \
  --repo /path/to/application \
  --run RUN_ID \
  --issue "owner/repository#123"
```

issue、recipe、明示的なモデルデータ許可を指定して全段階を実行する例です。`--through` を追加すると指定した段階までで停止します。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --recipe /absolute/path/to/preview-recipe.json \
  --allow-model-data
```

verifyが停止したrunでは、`status` の `verification_recovery.classification` に失敗原因の分類が表示されます。`candidate_revision_required` は候補変更の検査失敗を示し、`retry_environment` は型付きの一時的な環境失敗を示します。`unknown` は根拠が不足しており、失敗原因を特定できない状態です。`candidate_revision_required` の場合は `start --recover-from RUN_ID` で新しいrunを開始します。`retry_environment` は元のrunに対してverifyを再実行します。

`--recover-from` は元runの固定候補とprovenanceを記録した別のrunを作ります。元runは変更されず、新runではissueのbindと各段階のレビュー承認を改めて行います。Scoped runから復旧する場合も、通常のScoped operationと同様に現在の `--self-host-grant` と `--recipe` を指定してください。grantとrecipeは元runのscopeに一致する必要があります。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --recover-from OLD_RUN_ID \
  --issue "owner/repository#123" \
  --recipe /absolute/path/to/preview-recipe.json \
  --self-host-grant /absolute/path/to/self-host-grant.json \
  --allow-model-data
```

`stage` は1段階を直接実行し、`status` は安全に絞ったrun状態を表示します。`graph query` は固定コミットに基づくsource graphを検索します。`graph export` はレビュー済みgraphを決定的なJSONとして出力します。出力にはrun ID、pinned revision、graph schema、件数、node/edgeのID・kind・相対path・blob/size、edgeのpinned locationと許可済みprovenanceだけを含みます。ソースexcerpt、evidence本文、issue、user、model情報、その他のartifact fieldsは含めません。`serve` は検証済みの同じsnapshotをloopbackで提供し、終了時にcontainerを停止・削除します。

```sh
python3 plugins/factory/bin/factory stage verify --repo /path/to/application --run RUN_ID --allow-model-data
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory graph query "payment" --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory graph export --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory serve --repo /path/to/application --run RUN_ID
```

graph queryの新規graph結果には `graph_schema_version: 2` と、edgeごとの許可済み `evidence.provenance` が含まれます。`graph export` 自体の `schema_version` は1です。旧形式の承認済みgraphではqueryは元の結果形を保って `graph_schema_version` を省き、exportは `graph_schema_version: 1` を示します。どちらも保存時に存在しなかったprovenanceは補いません。

## Self-hostの操作

対象repositoryの外にある信頼済みworking directoryから、導入済みのrunnerを実行してください。`factory self-host identity` はactive runnerの `runner_sha256` だけを表示します。`factory self-host receipt --repo PATH --run RUN --self-host-grant ABS --recipe PATH` は完了済みrunを読み取り専用で検証し、結果を表示します。receiptはインストールを行いません。

Scoped operationには、次の10キーだけを持つJSON grantを作成します。`paths`には1〜12件のcase-sensitiveなrepository相対pathを指定します。hard-deny対象はpathをgrantに記載しても拒否されます。

```json
{
  "schema_version": 1,
  "repo_root": "/absolute/canonical/worktree/path",
  "git_common_dir": "/absolute/canonical/git/common/path",
  "base_revision": "<full Git object ID>",
  "issue": "owner/repository#123",
  "issue_sha256": "<64 lowercase hex>",
  "paths": ["README.md"],
  "runner_sha256": "<64 lowercase hex>",
  "recipe_sha256": "<64 lowercase hex>",
  "image_id": "sha256:<64 lowercase hex>"
}
```

`base_revision`はfull object IDです。`issue_sha256`はそのbase、canonical repository/issue number、title、bodyを結びます。`issue`とそのdigestは導入済みtrusted runnerの `factory.self_host.issue_reference(issue)` と `factory.self_host.issue_digest(issue, base_revision)`、`runner_sha256`は `factory self-host identity` の出力または同じrunnerの `factory.self_host.runner_sha256()` を使います。recipe digestは導入済みrunnerの `factory.preview.normalize_recipe(recipe)` の戻り値を次のcanonical JSON形式でUTF-8化してSHA-256を計算します。

```python
from factory import preview
import hashlib, json

normalized = preview.normalize_recipe(recipe)
recipe_sha256 = hashlib.sha256(
    json.dumps(normalized, ensure_ascii=False, allow_nan=False,
               sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()
```

`image_id`はnormalized recipeに指定するimmutableな `sha256:<64 lowercase hex>` と一致させます。

grantはtarget checkoutとGit common directoryの外に置くcaller-owned regular fileとし、symlinkでなく、group/world writableにせず、16 KiB以下にします。Scoped operationでは `start`、`stage`、`issue`、`serve` に絶対pathの `--self-host-grant ABS` とoperator作成の `--recipe PATH` を渡します。既存CLIで必要な `--allow-model-data` の許可も引き続き必要です。

## Preview recipeの例

recipeはUTF-8 JSONで作成し、対象リポジトリの外に保存してください。次の例は `index.html` を返す静的preview用です。3種類の検査を明示し、ホストの環境変数や認証情報をrecipeに含めません。イメージは先にoperatorが検査してローカルに用意してください。実行時には実際のimage IDとsnapshot digestが固定され、別のイメージやsnapshotに置き換わるとgateが停止します。

`acceptance` checkには任意で `acceptance_contract` を付けられます。これは実行しない公開仕様で、`path` はrepository相対path、`expected_format` は期待する形式、`properties` は重複しない検証property IDの配列です。仕様・実装・独立レビューに渡す項目はcheck ID、説明、公開契約に限定されます。

同じ終了コードで異なる失敗条件を区別したいcheckには、任意の `diagnostic_ids` で許可するIDをcheckごとに列挙します。現在の固定IDは `format_mismatch`（期待形式との不一致）と `missing_expected_field`（期待するfieldの欠落）です。失敗時に診断IDを返す場合、出力は `factory-diagnostic:<ID>\n` の1行だけにし、stdoutまたはstderrの片方だけに出してください。もう片方は空である必要があります。checkに列挙されていないID、追加の出力、byte数不一致、切り詰め、timeout時のmarkerは公開せず、診断を `diagnostic_suppressed` とします。`diagnostic_ids` を指定しない既存recipeの終了コード・timeout判定は従来どおりです。

```json
{
  "version": 1,
  "image": "python:3.12-slim",
  "argv": ["python3", "-I", "-m", "http.server", "8080", "--bind", "127.0.0.1", "--directory", "/workspace"],
  "port": 8080,
  "health_path": "/",
  "checks": [
    {
      "id": "static-index",
      "category": "static",
      "description": "Confirm the exported site entrypoint exists.",
      "argv": ["python3", "-I", "-c", "from pathlib import Path; assert Path('/workspace/index.html').is_file()"]
    },
    {
      "id": "acceptance-http",
      "category": "acceptance",
      "description": "Confirm the preview responds with HTTP success.",
      "acceptance_contract": {
        "path": "index.html",
        "expected_format": "HTTP 200 response",
        "properties": ["http_status"]
      },
      "argv": ["python3", "-I", "-c", "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8080/', timeout=2).status == 200"]
    },
    {
      "id": "red-team-egress",
      "category": "red_team",
      "description": "Confirm the preview container cannot reach an external TCP endpoint.",
      "argv": ["python3", "-I", "-c", "import socket; s=socket.socket(); s.settimeout(1); result=s.connect_ex(('203.0.113.1', 80)); s.close(); raise SystemExit(result == 0)"]
    }
  ]
}
```

recipeの形式と実行制約は[plugins/factory/factory/preview.py](plugins/factory/factory/preview.py)で定義しています。任意のcheck commandもoperatorが作成し、recipeで明示します。

## Lean検証pilot

このプロジェクトには、注文状態遷移の性質をLeanで検証し、mutantとPython runtime fixtureで反例を確かめる小さなpilotがあります。証明の範囲はその有限モデルに限られ、factoryや顧客アプリケーション全体の正しさは証明しません。詳細は[docs/lean.md](docs/lean.md)を参照してください。
