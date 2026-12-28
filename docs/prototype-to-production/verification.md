## 検証記録

### 2026年12月28日（0.17.0 向け導入ガイド）

0.17.0 は未公開のため、`main` の `e74d7cd`（版番号 0.16.0）で、架空の試作2件を実行した。
環境は Linux、Python 3.13.18、Claude Code 2.1.358（`claude-opus-5-5`）、Docker 29.10.2、
イメージは `python:3.11-slim` と `node:22-slim`。Codex CLI、macOS、WSL、Python 3.14 以降は未検証。

| 試作 | run | 結果 |
| --- | --- | --- |
| HRMS | `fa0cb770…` | report まで完走。リスク `medium`。syntax、examples、all-small が PASS。レビュー用コミット `dcc1c093…`、差分は `progress.py` のみ。`serve` の起動と終了、別の clone への取り込み後の3例を確認した |
| 漫画家になろう | `b5265945…` | implement まで通過。リスク `high` で `change_risk_approval_required`。人の承認は行っておらず、preview 以降は未実行 |

試作、Issue、レシピは今回作った架空のもので、内容はガイドに全文を載せている。
ガイドの試作作成コマンドとレシピ検査は、掲載した文面から取り出して再実行し、2件とも受理された。
モデルを使う工程は1回ずつの実測で、再実行していない。

#142 のマージ後の `main`（`382a96a`）を取り込んだ状態では、モデルを使う工程を再実行していない。
2件のレシピ検査と、変更ファイルが検査の名指しに当たるかの判定（`progress.py` は当たらず、`game.js` は当たる）だけを確認した。

### 2026年12月18日

- v0.14.12 の別サンプルで検証した。旧匿名 ID は `aa7ee7ae…` だった。
- プレビューは HTTP 200 を返した。構文を含む確認は基準版 1/5、候補版 5/5 で、1,600 組を確認した。
- 同じ候補の再検査は 3/3 だった。

### 2026年12月21日

v0.14.11 で架空のサンプルを検証した。

- 旧実行 `8215f8d9…` は `paused_for_issue_decision` で停止した。再実行時に `master` だけの一致を求めるか、`review` を含む辞書全体の一致を求めるかが曖昧だった。
- 新サンプルのプロトタイプ実行 `16ba65d9…` は graph まで完了し、requirements は issue 待ちとなった。graph query と export を確認した。
- 別の実行 `ee619b99…` では架空 issue を指定し、requirements の完了を確認した。

### Factory の実行結果

- 実行 `ee619b99…` は analyze、graph、requirements、spec、implement、preview、verify を通過した。指定した到達点は verify で、report は未実行。
- verify の静的確認、受け入れ確認、Red Team 確認が通過した。レシピの 5 項目と回帰確認 3 項目が通過した。
- 基準コミットと Factory のレビュー用コミットの差分は 2 ファイルだった。作業ツリーの未コミット差分はなく、`git diff --check` も通過した。プレビューの残存コンテナは 0 件だった。
- この実行結果は同梱見本の独立比較とは別に記録した。

### 受け入れ確認の対応

実行 `ee619b99…` の `acceptance_mapping` は `approved`、`evaluated` だった。要件と基準の未対応はともに 0 件だった。以下はこの実行の対応で、`knowledge.md` の `R1` 等とは別の採番を使う。

| 要件 | 基準 | 確認 ID |
| --- | --- | --- |
| `REQ-001` | `AC-001` | `reconcile` |
| `REQ-002` | `AC-002` | `reconcile` |
| `REQ-003` | `AC-003` | `reconcile` |
| `REQ-004` | `AC-004` | `reconcile`, `unit-cases` |
| `REQ-005` | `AC-005` | `reconcile`, `unit-cases` |
| `REQ-006` | `AC-006` | `reconcile`, `unit-cases` |
| `REQ-007` | `AC-007` | `scope` |
| `REQ-008` | `AC-008` | `unit-cases` |

### 生成コミットの独立確認

- レビュー用コミットから `logic.py` と `test_logic.py` のみを一時フォルダへ抽出した。差分では、現行と取得の和集合を `master`、現行にあって今回取得できなかった項目を `review` にしてソートする処理と、入力不変・空入力・再実行のテストを確認した。
- 同梱の `check_sample.py` を抽出先に対して実行し、1,600 組が通過した。これは生成コミットの検査で、下記の同梱見本 `candidate/` の Docker 比較とは別の実行だった。

### 実行環境

- ホストは macOS 27.3、arm64、Python 3.14.6、Git 2.54.0、Codex CLI 0.162.1。Docker 29.10.2 でローカルの `python:3.12-slim` を使用した。
- Factory はプラグイン同梱 CLI v0.14.11 から実行した。Docker 比較も同版の preview を使用した。

### Docker による同梱見本の独立比較

| 確認 | 基準版 | 同梱見本 `candidate/` |
| --- | --- | --- |
| プレビュー | HTTP 200 | HTTP 200 |
| レシピの確認 | 1/5 | 5/5 |
| 回帰確認 | 0/3 | 3/3 |
| 未対応の回帰確認 ID | 拒否 | 拒否 |
| コンテナの停止と削除 | 成功 | 成功 |

基準版で合格したのは構文確認だった。対象ファイルの変更を求める `scope` は、基準版が不合格になる設計とした。回帰確認は同じ候補の指定項目を再実行した結果であり、利用者との互換性は未確認。

外部ネットワークを無効にし、ローカルにあるイメージを使用した。レシピの SHA-256 は `5559ce5ce131cea0773cc9679d09599e61aff2b8c03a3ecbad570c97b93fb821`。

### 確認範囲

実行したのはプラグイン同梱 CLI。自然文プロンプトでクライアントが同じ操作を行うかは未検証。UI、他の OS、外部接続、呼出元との連携、本番環境も未確認。

### knowledge CLI の任意演習

- 使い捨ての架空リポジトリで、ガイドの `facts add` と `rules add` を実行した。返された完全な fact ID を指定し、`facts list` で facts 1 件、rules 1 件を確認した。
- 別の独立リポジトリでは facts、rules とも 0 件だった。
- 根拠ファイルを変更して新しいコミットを指定すると、現行の facts、rules はともに 0 件となり、各 1 件が `stale_revision_changed` として表示された。
- 承認はこの架空演習の記録に限った。実案件の承認や Factory の要件への自動反映は確認対象外とした。
