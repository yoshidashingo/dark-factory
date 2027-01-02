# 仕組みと主な機能

[English](features.md) • 日本語

Factoryの全体の仕組みと、コードグラフ、CodeKBを説明します。使い方は[README](../README-ja.md)、この作りにした理由は[大原則](principles-ja.md)を参照してください。

コマンドはすべてfactoryをcloneしたディレクトリで実行し、`--repo` に対象のアプリを指定します。

## 全体の仕組み

Factoryは、手元で動くPythonのコマンドです。Claude Code、Codex、OpenCodeのスキルも、同じコマンドを呼びます。

```mermaid
flowchart LR
  P[人] --> C[factoryコマンド]
  S[Claude Code / Codex / OpenCode<br>のスキル] --> C
  C --> W[工程とゲート]
  W -->|固定したコミットを読む| G[(対象リポジトリのGit)]
  W -->|作成とレビュー| M[モデルのCLI<br>Codex または Claude Code]
  W -->|プレビューと検査| D[ローカルのDocker]
  W --> K[(対象リポジトリの codekb/)]
  H[GitHub Issue] -->|ghで読むだけ| C
```

工程は次の順に進みます。8工程のすべてで、作成者とは別のレビュアー（モデル）の合格と、`--allow-model-data` が必要です。

| 工程 | 作る人 | 主な入力 | できるもの | 追加の条件 |
| --- | --- | --- | --- | --- |
| `analyze` | プログラム | 固定したコミット | ファイルの抜粋とパスの検査結果 | 名前か内容が認証情報の検査に当たるファイルがないこと |
| `graph` | プログラム | `analyze` の結果 | ソースグラフ | |
| `requirements` | モデル | Issue、分析、グラフ | 要件（`REQ-001` など、最大24件）。不明点があれば質問 | Issueが結び付き、`adopt` 判定があること |
| `spec` | モデル | 要件、レシピの検査の一覧 | 仕様と受け入れ条件（最大40件） | |
| `implement` | モデル | 要件、仕様、ソース | 変更案と変更リスクの評価 | 仕様のときと同じレシピ |
| `preview` | プログラム | 変更案、レシピ | レビュー用ブランチとDockerでの起動確認 | レシピ。高リスクは人のロールバック承認。`unknown` は承認があってもここで停止 |
| `verify` | プログラム | プレビュー、レシピ | 検査の実行結果 | 設定した検査がすべて成功 |
| `report` | プログラム | ここまでの記録、レシピ | `report.md` | プレビューと同じレシピ。高リスクはロールバック承認 |

工程の定義は `factory workflow` で表示できます。

## コードグラフ

ソースグラフは、固定したコミットのファイルを静的に読んで、プログラムが作ります。作成そのものにモデルは使いません（`start --through graph` は、レビューにモデルを使います）。対象リポジトリのコードは実行しません。

```mermaid
flowchart LR
  T[コミットの<br>ファイル一覧] --> A[除外と抜粋<br>analyze] --> F[ファイルの点と<br>依存の線] --> J[(graph.json)]
  A --> Y[Pythonの<br>定義と参照] --> J
```

| 要素 | 内容 |
| --- | --- |
| 点 | ファイル。Pythonは定義と参照も持つ |
| 線 `imports` | Pythonの `import` |
| 線 `tests` | テストからの `import` |
| 線 `documents` | Markdownのリンクとwikiリンク |
| 線 `python_reference` | Pythonの参照と定義の対応（静的な推定） |

各線には、コミット、ファイル、行が付きます。

**限界**

- Python以外のコードは、ファイルが点になるだけで、依存の線はありません（[#134](https://github.com/yoshidashingo/factory/issues/134)）。
- Pythonの定義と参照は、4,000文字以下のファイルからだけ取ります。`import` はそれより大きいファイルからも読みます。
- 上限は2,000ファイル、1ファイル1 MiB、合計16 MiB、線20,000本です。バイナリ、UTF-8でないテキスト、シンボリックリンク、サブモジュールは除きます。認証情報の検査に当たるファイルがあると、グラフを作る前に `analyze` で止まります。
- 動的な呼び出しは解決できません。

`graph query` は、指定した語がパスか抜粋（先頭4,000文字まで）に含まれるファイルと、そのファイルにつながる線を返します。承認されたグラフは `codekb/graphs/graph.json` にステージします。CodeKBは別の仕組みで、`codekb draft` は `graph.json` を読みません。詳しくは[ソースグラフとツール](source-tools.md)を参照してください。

## CodeKB

CodeKBは、1つのリポジトリを説明する9つのMarkdown文書です。各説明には、根拠のファイルと行が付きます（「該当なし」の項目は、代わりに確認した範囲を記録します）。`codekb/docs/` に保存します。通常のrunが自動で作ることはありません。

### 文書の種類

「主な使いどころ」は使い方の例です。Factoryが使い方を制限することはありません。

| 文書 | 書かれること | 主な使いどころ |
| --- | --- | --- |
| `business-overview.md` | 業務領域、目的、主な機能 | 初めて関わる人の全体把握 |
| `architecture.md` | 構成、コンポーネントの関係、データの流れ、業務処理の流れ（図つき） | 設計の相談、影響範囲の見当 |
| `code-structure.md` | モジュール、ファイルの分類、実装パターン | 直す場所を探す |
| `api-documentation.md` | 外部API、内部API、エンドポイント、契約 | 連携と互換性の確認 |
| `component-inventory.md` | コンポーネントと依存先の一覧 | 変更の影響の確認 |
| `technology-stack.md` | 言語、フレームワーク、ライブラリと版 | 環境構築、更新の計画 |
| `dependencies.md` | 外部依存、パッケージ間の依存 | 依存の更新と監査 |
| `code-quality-assessment.md` | テスト、lint、CI/CD、文書、技術的負債 | 改善の計画 |
| `reverse-engineering-timestamp.md` | 対象コミット、解析範囲、根拠の記録（Factoryが作成） | 鮮度と読み漏れの確認 |

### 作成から保存まで

```mermaid
flowchart LR
  D[codekb draft<br>作成側が8文書を作成] --> R[別のセッションが<br>レビュー]
  R -->|指摘| F[作成側が修正] --> R
  R -->|合格| H[codekb show<br>人が読む] --> S[codekb save<br>端末で承認してステージ] --> T[codekb status<br>鮮度を確認]
  R -->|BLOCK| N[--continue-draft] --> F
  T -->|stale| D
```

```sh
python3 plugins/factory/launcher/factory codekb draft \
  --repo /path/to/application --language ja --allow-model-data
python3 plugins/factory/launcher/factory codekb show --repo /path/to/application --draft DRAFT_ID
python3 plugins/factory/launcher/factory codekb save \
  --repo /path/to/application --draft DRAFT_ID --approve DIGEST
```

- `save` は本人が端末で実行し、確認コードを9回以上入力します。そのあとのコミットは自分で行います。
- runがCodeKBを読むのは `requirements` と `spec` だけで、合計48,000バイトまでです。`current` で、手元のクローンに承認の記録がある文書だけを使います。
- ソースは最大12回に分けて送り、1回は160,000バイトまでです。入らないファイルは `skimmed`（一部だけ）か `unread`（未読）と記録します。レビューに合格しても、文書に誤りがないことの証明にはなりません。

**実測した時間**: 79ファイルの非公開TypeScriptリポジトリ1つを、Claude Code、`--parallel 3` で測ったときは、約34回のモデル呼び出しで約3時間13分でした。1つのリポジトリで1回だけ測った値で、ほかのリポジトリでの時間を保証するものではありません。`--max-minutes` で全体の時間を制限でき、中断しても同じコマンドで続けられます。

詳しくは[CodeKB](codekb.md)を参照してください。

### CodeKBと実装の乖離を検知する

`codekb status` は、CodeKBを作ったコミットと `HEAD` のソースを比べます。

| `status` | 意味 |
| --- | --- |
| `current` | ソースが変わっていない |
| `stale` | コミット済みのソースが変わった |
| `missing` | まだ作っていない |
| `unknown` | 確認できない（`reason` に理由） |

- **終了コードはどの状態でも0です。** 自動化では、出力のJSONの `status` を読んでください。
- CodeKBなどFactoryが作るファイルを除き、コミット済みのファイルが1つでも変わると `stale` になります。文書だけの変更でも同じです。
- `stale` の文書はrunに渡らないので、古い内容が工程に混ざることはありません。
- **自動で作り直すことはできません。** 作り直しにはモデルへの送信の同意と時間、保存には人の端末操作が必要で、差分だけの更新もありません。

このため、下の設定例は**警告だけ**を出し、コミットやマージは止めません。コミットのたびではなく、リリースの前に作り直してください。Factoryにhookは同梱していないので、対象のアプリにコピーして使います。Factoryのcloneの場所は `FACTORY`（以前の名前の `DARK_FACTORY` も可）で指定します。どちらもなければ、`$HOME/factory`、`$HOME/dark-factory` の順に探します。Factoryの起動ファイルがない場所は飛ばします。以前の設定例を使っている場合は、まとめてコピーし直してください。cloneが見つからない場合は何も表示しません。FactoryにはPython 3.12か3.14が必要です（`python3` が古い場合は、導入済みの `python3.14` か `python3.12` で起動し直します）。状態を確認できないと `CodeKB: check_failed` と表示します。

<details>
<summary>1. 共通のスクリプト（下の3つが使います）</summary>

アプリの `scripts/codekb-status.sh` に保存します。

```sh
#!/bin/sh
# scripts/codekb-status.sh: CodeKBの確認が必要なときだけ1行表示する。失敗させない。
for root in "${FACTORY:-}" "${DARK_FACTORY:-}" "$HOME/factory" "$HOME/dark-factory"; do
  factory="$root/plugins/factory/launcher/factory"
  [ -f "$factory" ] || factory="$root/plugins/factory/bin/factory"  # 0.18.8 and earlier
  [ -n "$root" ] && [ -f "$factory" ] && break
done
[ -f "$factory" ] || exit 0
python3 "$factory" codekb status --repo "${1:-.}" 2>/dev/null | python3 -c '
import json, sys
try:
    state = json.load(sys.stdin)["status"]
except Exception:
    state = "check_failed"
if state in ("stale", "unknown", "check_failed"):
    print("CodeKB: " + state)
'
exit 0
```

</details>

<details>
<summary>2. Gitの post-commit hook（人、Claude Code、Codexのコミット）</summary>

`git rev-parse --git-path hooks` で表示されるフォルダーの `post-commit` に保存し、`chmod +x` します。すでに `post-commit` がある場合は上書きしないでください。それがシェルスクリプトなら、最後の2行をそのファイルに足します（`exit` より前）。ほかの言語の場合は、そこからこの2行を実行する処理を呼び出してください。hookは各自のクローンごとの設定です。

```sh
#!/bin/sh
root="$(git rev-parse --show-toplevel)"
sh "$root/scripts/codekb-status.sh" "$root" >&2
```

</details>

<details>
<summary>3. Claude Codeの PostToolUse hook</summary>

Claude Codeが実行した `git commit` のあとに、結果をClaudeにも伝えます。コマンドに `git commit` という文字列がある場合だけ動きます（`git -C ... commit` や別名は対象外です）。確認するのは、プロジェクトのフォルダーです。まず次を `scripts/codekb-claude-hook.py` に保存します。

```python
#!/usr/bin/env python3
# scripts/codekb-claude-hook.py
import json, os, subprocess, sys

event = json.load(sys.stdin)
if "git commit" not in event.get("tool_input", {}).get("command", ""):
    sys.exit()
root = os.environ.get("CLAUDE_PROJECT_DIR", ".")
result = subprocess.run(["sh", os.path.join(root, "scripts/codekb-status.sh"), root],
                        capture_output=True, text=True, timeout=50)
message = result.stdout.strip()
if message:
    print(json.dumps({"systemMessage": message, "hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": message}}))
```

次を `.claude/settings.json` に追加します。ファイルや `PostToolUse` がすでにある場合は、置き換えずに項目を足してください。

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "[ ! -f \"$CLAUDE_PROJECT_DIR/scripts/codekb-claude-hook.py\" ] || python3 \"$CLAUDE_PROJECT_DIR/scripts/codekb-claude-hook.py\"",
            "timeout": 60
          }
        ]
      }
    ]
  }
}
```

</details>

<details>
<summary>4. GitHub Actions（プルリクエストに警告）</summary>

モデルは呼ばず、認証情報も使いません。確認に失敗しても、チェックは失敗にしません。ソースを変えるプルリクエストには、ほぼ毎回警告が出ます。Factoryの版はタグで固定しています。

```yaml
# .github/workflows/codekb-status.yml
name: CodeKB status
on: pull_request
permissions:
  contents: read
jobs:
  codekb:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        continue-on-error: true
      - name: Warn when the CodeKB needs attention
        continue-on-error: true
        run: |
          git clone --depth 1 --branch v0.18.8 \
            https://github.com/yoshidashingo/factory.git "$RUNNER_TEMP/factory" ||
            { echo "::warning::CodeKB: check_failed"; exit 0; }
          message="$(FACTORY="$RUNNER_TEMP/factory" sh scripts/codekb-status.sh .)" ||
            message="CodeKB: check_failed"
          if [ -n "$message" ]; then echo "::warning::$message"; fi
```

</details>
