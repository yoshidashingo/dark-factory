# 互換性の確認結果

配布物を導入し、更新し、使えるところまでを、どの環境で確かめたかの記録です。確認の種類は次の3つに分けます。

- **実行**: その環境で実際に動かした結果です。
- **代替**: 模擬の端末やコンテナで確かめた結果です。その環境で動いた証拠にはなりません。
- **未確認**: 動かしていません。

## 環境ごとの状況

| 環境 | 導入と更新 | グラフ生成まで | 要件整理以降 | 端末での本人確認 |
|---|---|---|---|---|
| Linux x86_64（Ubuntu 24.04のコンテナ） | 実行 | 実行（実モデル） | 代替（模擬のモデル）。プレビューは実際のDockerでも実行 | 代替（疑似端末） |
| macOS arm64 | 0.14系で実行。0.15.0は未確認 | 0.15.0は未確認 | 未確認 | 未確認 |
| WSL | 未確認 | 未確認 | 未確認 | 未確認 |
| ネイティブWindows | 非対応 | 非対応 | 非対応 | 非対応 |

macOSとWSLを確認していないのは、0.15.0の検証環境がLinuxのコンテナだけだったためです。WSLはLinuxと同じ経路で動く想定ですが、端末での本人確認、ファイルロック、一時ファイルの後始末は、WSLで確かめるまで動作確認済みとは扱いません。[対応環境](runtime-controls.md#platforms)も参照してください。

## 0.15.0の候補で確かめたこと（2026-12-24）

| 項目 | 値 |
|---|---|
| OS | Ubuntu 24.04.5 LTS、Linux 6.18、x86_64 |
| Python / Git | 3.13.18 / 2.43.0 |
| Codex CLI / Claude Code | 0.162.1 / 2.1.358 |
| ソース | `80d6826e6d186d133d579973525acab2fb77699e` |
| Codex向けZIPのSHA-256 | `8fe8c3690824a1d84ee56b24b398ffa8334bbc38299539ba9d722f2e85b881eb` |
| Claude Code向けZIPのSHA-256 | `c258f6ec6ccd59d70c21e75419b5323c54fb0401fc5ef13c9bb943b5e06c5ad8` |

この候補より後の変更と、公開した版での再確認は、[Releases](https://github.com/yoshidashingo/dark-factory/releases)の該当ページに記録します。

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

- 0.15.0で動かした後に0.14.14へ戻さないでください。0.15.0で `implement` を始めたrun、CodeKBを使うrun、期待値を承認したrunは、0.14.14では読めません。0.14.14は処理を止めますが、表示は `operation_failed` と `StateError` だけで、版の違いが原因だとは分かりません。
- 0.14.14で作ったrunは、新しい版で読み込んで続けられます。

## ソースグラフの版5（4,000文字を超えるPythonファイルのimport）

解析に4,000文字を超えるPythonファイルがあるrunは、ファイル全体から読んだ`import`を解析結果の`python_imports`に保存し、`schema_version` 5のグラフを作ります。ほかのrunは版4のままです。版4のグラフと、`python_imports`のない解析結果は、新しい版でも読めます。

版5に対応する版から戻した場合、対応前の版は次のように動きます。

| 対象 | 対応前の版の動き |
|---|---|
| 版5のグラフのレビュー、`graph export`、保存 | 拒否する |
| グラフのレビューを通過し、`requirements`をまだ通過していないrunを再開する | `requirements`、`spec`、`implement`が止まる。表示は`operation_failed`と`ValueError`だけで、版の違いが原因だとは分からない |
| `requirements`を通過した後のrunを再開する | 版を確かめずに、版5の`nodes`と`edges`を`spec`、`implement`、リスク判定で使う |
| `analyze`の後で止めたrunを再開する | `python_imports`を無視して版4のグラフを作る |
| コミット済みの版5の`.dark-factory/graphs/graph.json` | 保存と、保存済みの内容の表示が止まる |

### 変更前後の件数

このリポジトリのコミット`9207a0e`で数えた値です。確かめた環境はLinux x86_64（Ubuntu 24.04.5 LTSのコンテナ、Python 3.13.18、Git 2.43.0）だけで、実モデル、macOS、WSLでは確かめていません。

| 項目 | 変更前 | 変更後 |
|---|---|---|
| `.py`ファイル / 抜粋が切れた`.py`ファイル | 118 / 101 | 118 / 101 |
| `python_excerpt_truncated`による省略 | 101 | 0 |
| ノード / 辺 | 188 / 61 | 188 / 290 |
| `plugins/`から出る、文書参照ではない辺 | 1 | 226 |

変更後の件数は、次のコマンドをリポジトリのルートで実行すると再現できます（版、ノード数、辺の数、省略理由の順に表示します）。

```console
PYTHONPATH=plugins/factory python3 -c 'from factory import sources; repo = sources.Repository("."); g = sources.build_graph(sources.analyze(repo, "9207a0e")); s = g["summary"]; print(g["schema_version"], s["node_count"], s["edge_count"], s["python_omissions"]["counts"])'
```

## 確認を追加する手順

macOSまたはWSLで確かめるときは、同じコミットから作った配布物で次を実行し、OS、Python、Git、CLIの版、ソースのコミットとともに結果を記録してください。

1. `scripts/factory_package_smoke.py` で導入を、`--upgrade-from` で旧版からの更新を確かめる。
2. 日本語と空白を含むパスのGitリポジトリで、`start`、`status`、`graph query` を実行する。
3. 端末で `approval approve` を実行し、確認コードが表示されることと、誤ったコードでは承認されないことを確かめる。
4. プレビューの起動後に止める。
   - `preview` または `verify` の工程を実行し、別の端末の `docker ps` に `dark-factory-preview-` で始まるコンテナが表示されるまで待つ。表示される前に止めた場合は、この確認をしたことにならないので、やり直す。
   - 表示されている間にCtrl-Cで止め、同じ名前のコンテナが `docker ps --all` から消えたことを確かめる。停止時に `preview_leftover` が表示された場合は、数秒待ってからもう一度確かめる。
   - 同じrunを再開できることを確かめる。
