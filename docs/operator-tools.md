# ローカル運用ツール

この文書のコマンドはローカルの候補リポジトリとrun状態を扱います。各PythonスクリプトはJSONを標準出力へ返し、issue本文やartifact本文は一覧・メトリクスへ出しません。

## 事前診断とrecipe検証

```sh
python3 scripts/factory_doctor.py --json
python3 scripts/factory_recipe_check.py --repo /path/to/target --recipe /path/to/recipe.json
```

`factory_doctor.py` はPython、Git、GitHub CLI、Codex CLI、Claude Code、Dockerを診断します。モデルを使う工程に必要なのは、CodexとClaude Codeのうち選んだ一方だけです。終了コードも、どちらか一方が使えれば0になります（ほかの項目がすべて `available` の場合）。環境変数 `DARK_FACTORY_AGENT_RUNTIME` を設定しているときは、その実行系が使える必要があります。Codexの診断では、空の一時 `CODEX_HOME` から版、無効化機能、`exec` の必要なオプションをローカルで確認します。Claude Codeの診断では、空の一時 `CLAUDE_CONFIG_DIR` から版と必要なオプションをローカルで確認します。Docker daemonへ接続するのはローカルUnix socket（Windowsではlocal named pipe）だけです。TCP、SSH、その他のremote contextは接続せず、`remote_not_probed` として報告します。診断はissueの取得、認証、model呼び出し、Dockerコンテナ起動を行いません。

`factory_recipe_check.py` はrecipeを読み、重複JSONキー、重複check ID、必須カテゴリ、recipeの配置場所、既存のpreview正規化規則を確認します。Dockerもmodelも起動しません。recipeは対象リポジトリの外に置き、`static`、`acceptance`、`red_team` のcheckを含めます。`examples/cli-preview-recipe.json` は3カテゴリを1つずつ含むCLI preview用の例です。

受け入れ検査が意図的な要件違反を見つけるかは、`factory_mutation_check.py` で確かめます。使い方は[受け入れ検査の証拠](acceptance-evidence.md)を参照してください。

## run一覧と候補メトリクス

```sh
python3 scripts/factory_run_index.py --repo /path/to/target --stage verify --verdict WAIT
factory status --repo /path/to/target --run 0123456789abcdef0123456789abcdef \
  | python3 scripts/factory_run_metrics.py
```

run indexはrun ID、issue番号、現在のstage、`PASS` / `WAIT` / `BLOCK` / `FAILED` / `UNKNOWN`だけを返します。metricsはstageごとの試行数、成功数、限定分類の停止理由を返します。結果はローカル候補runの集計であり、production DORA指標ではありません。未知または不整合の理由は `unknown_reason_records` に残します。

## Timeout、再試行、イベント

`start`、`stage`、`issue`、`queue run` で `--agent-timeout STAGE:ROLE=SECONDS` を指定できます。stageは組み込みstage名、roleは `worker` または `reviewer`、秒数は30〜7200です。指定しない場合は1800秒です。同じstage/roleを複数回指定するとCLIは停止します。実行履歴ではrequested timeout、effective timeout、観測した経過時間を分けて保存します。

再試行の対象は、保存済みattemptで明示された `model_timeout` に限られます。拒否、応答契約違反、reviewerの `BLOCK` は自動再試行しません。stageのattempt上限はresumeをまたいで保存され、1 stageあたり合計3回です。上限に達したrunは新しいrunまたは人間による明示操作が必要です。

`--events` はJSONLの進行イベントを標準エラーへ出します。標準出力の最終JSONはそのままです。イベントの許可フィールドはUTC時刻、run ID、stage、attempt番号、`started` / `waiting` / `passed` / `blocked` / `failed` 状態だけです。prompt、issue、artifact、review本文は含みません。イベント書き込み失敗はstage判定を変更しません。

例:

```sh
factory start --repo /path/to/target --issue-fixture /tmp/issue.json \
  --issue example/repo#42 --through verify --allow-model-data \
  --recipe /path/to/recipe.json \
  --agent-timeout implement:worker=600 --agent-timeout verify:reviewer=900 \
  --events 2>factory-progress.jsonl
```

## Codex CLI 0.179.0の実行時確認

実行器が要求する版は、`gpt-6.3-astra` への変更で `0.179.0` になりました。2026-12-30に macOS arm64 で、次を確認しました。

- `factory_doctor.py` の `checks.codex` は `0.179.0` で `available` / `verified`、`0.162.1` で `unsupported` でした。
- `CodexAgents.respond` の実呼び出し1回が `gpt-6.3-astra`、`max` で完了しました。providerが解決したmodel名とeffortはJSONL応答に含まれず、`unobserved` です。
- 確認した環境は通信にプロキシ変数が必要だったため、確認用のプロセス内だけで子プロセスへ追加しました。Factory自体はプロキシ変数を渡しません。
- `0.162.1` は同じmodelを `model_not_found`（HTTP 400）で拒否しました。

下の `0.162.1` の記録で行った `app-server` の設定確認は、`0.179.0` では行っていません。

## Codex CLI 0.162.1の実行時確認

2026-12-12に、Codex CLI `0.162.1` を空の一時 `HOME` / `CODEX_HOME` と一時作業ディレクトリから、modelを呼ばずに確認しました。probe環境は `PATH`、一時 `HOME`、一時 `CODEX_HOME`、一時 `TMPDIR`、`LANG=C.UTF-8` のみに限定しました。当時の実行器は `codex --version` の出力が `codex-cli 0.162.1` と完全一致しない場合、modelデータを渡す前に停止していました（現在の要求版は上の節を参照）。現在も、機能一覧で必要な6項目を要求し、いずれかが見えない、重複する、または `true` の場合も停止します。

確認したコマンドと結果:

```sh
codex --version
# codex-cli 0.162.1

codex --disable shell_tool --disable plugins --disable apps \
  --disable memories --disable request_permissions_tool --disable multi_agent \
  -c agents.enabled=false -c 'mcp_servers={}' features list
```

この版の `features list` は `shell_tool`、`plugins`、`apps`、`memories`、`request_permissions_tool`、`multi_agent` の各行を表示し、すべて `false` でした。`multi_agent` は無効化引数を省いた比較probeでは `true` と表示されたため、実行器の引数と事前確認へ含めています。

さらに同じ版の `app-server --stdio` を次の明示引数で起動し、JSON-RPC `initialize`、`config/read`、`mcpServerStatus/list` を送りました。

```sh
codex --disable shell_tool --disable plugins --disable apps \
  --disable memories --disable request_permissions_tool --disable multi_agent \
  -c agents.enabled=false -c 'mcp_servers={}' app-server --stdio
```

`config/read` の選択した有効設定では `agents.enabled=false`、`mcp_servers` が空、6機能がそれぞれ `false` であることを確認しました。`mcpServerStatus/list` は0件でした。設定レスポンス本文は記録・表示していません。`exec --help` では `--ephemeral`、`--ignore-user-config`、`--ignore-rules`、`--output-schema`、`--json`、`--disable`、`--skip-git-repo-check` を確認しました。doctorと実行器は、実際のstageデータを渡す前に版、機能一覧、必要な `exec` オプションを再確認します。

この確認で観測した範囲はCodex CLI `0.162.1` の機能スイッチ、選択した有効設定、空のMCP server一覧、`exec` のCLI optionだけです。model呼び出しは行っていません。providerが解決したmodel名・effortはこの確認では観測していないため、run記録でもJSONL応答に明示されない限り `unobserved` のままです。別バージョンの挙動、Windows実機、外部Docker、認証経路はこの確認からは主張しません。
