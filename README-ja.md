<h1 align="center">AI Dark Factory</h1>

<p align="center">
GitHub Issueからローカルのレビュー用ブランチと検証レポートを作るAIソフトウェアファクトリーです。
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

<p align="center">
<a href="#全体の仕組み">仕組み</a> •
<a href="#依頼の始め方">依頼の始め方</a> •
<a href="#クイックスタート">クイックスタート</a> •
<a href="#コードグラフ">コードグラフ</a> •
<a href="#codekb">CodeKB</a> •
<a href="#issueからレポートまで">使い方</a> •
<a href="#runが止まったら">止まったら</a> •
<a href="#安全と承認">安全と承認</a> •
<a href="#コードの場所">コード</a> •
<a href="#ガイド">ガイド</a>
</p>

AI Dark Factoryは、Issueをもとに要件、仕様、実装、検証を順に進めます。検査、独立したAIレビュー、人の承認のうち必要なものが揃わなければ、その工程で止まります。AIに変更案を作らせつつ、根拠を確かめてから採用したい場合に向いています。コマンドラインのほか、Claude Code、Codex、[OpenCode](#opencode)からも使えます。

```mermaid
flowchart TB
  subgraph plan[計画]
    direction LR
    A[分析] --> G[ソースグラフ] -->|Issue採用| R[要件] --> S[仕様]
  end
  subgraph delivery[実装と検証]
    direction LR
    I[実装] --> P[プレビュー] --> V[検証] --> O[報告]
  end
  plan --> delivery
  style plan fill:#eff6ff,stroke:#93c5fd,color:#172554
  style delivery fill:#f0fdfa,stroke:#5eead4,color:#134e4a
  classDef planning fill:#1e3a8a,stroke:#1e40af,color:#fff
  classDef build fill:#115e59,stroke:#0f766e,color:#fff
  class A,G,R,S planning
  class I,P,V,O build
  linkStyle default stroke:#64748b
```

- **得られるもの**: ローカルブランチ `factory/<RUN_ID>` と、レビューの判定や検査結果をまとめた `report.md`。
- **しないこと**: push、Pull Requestの作成、デプロイ、GitHubへの書き込み。既存のPull Requestやブランチを起点にすることもできません（[依頼の始め方](docs/entry-points.md)）。
- **最後に判断するのは人です**: レビューや検査にも見落としはあります。期待どおりに動くかどうかは、現場の具体例を使って人が確認してください。

この文書でよく使う用語は3つです。**run**は、特定のコミットを対象に上の工程を進める1回分の実行です。**ゲート**は、次の工程へ進むために満たす必要がある条件です。**レシピ**は、アプリをDockerでプレビューし、テストする方法を利用者が書いたJSONファイルです。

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
| `analyze` | プログラム | 固定したコミット | ファイルの抜粋とパスの検査結果 | 認証情報らしいファイルがないこと |
| `graph` | プログラム | `analyze` の結果 | ソースグラフ | |
| `requirements` | モデル | Issue、分析、グラフ | 要件（`REQ-001` など）。不明点があれば質問 | Issueが結び付き、`adopt` 判定があること |
| `spec` | モデル | 要件、レシピの検査の一覧 | 仕様と受け入れ条件 | |
| `implement` | モデル | 要件、仕様、ソース | 変更案と変更リスクの評価 | 仕様のときと同じレシピ |
| `preview` | プログラム | 変更案、レシピ | レビュー用ブランチとDockerでの起動確認 | レシピ。高リスクは人のロールバック承認。`unknown` は承認があってもここで停止 |
| `verify` | プログラム | プレビュー、レシピ | 検査の実行結果 | 設定した検査がすべて成功 |
| `report` | プログラム | ここまでの記録、レシピ | `report.md` | プレビューと同じレシピ。高リスクはロールバック承認 |

工程の定義は `factory workflow` で表示できます。

## 依頼の始め方

| やりたいこと | 始め方 |
| --- | --- |
| Issueを決めずにアプリを調べる | `start`（`factory:start`）。分析とソースグラフの作成で止まります。 |
| GitHub Issueから変更を作る | `start --issue`。途中のrunには `issue`（`factory:issue`）でIssueを結び付けます。 |
| Issueを立てずに試す | `--issue owner/repo#番号` と一緒に、`--issue-fixture` で依頼内容のJSONを渡します。 |
| 大きな依頼を分ける | `factory:issue-refine` で小さなIssueの案に分けます。案をIssueにしてから、`queue` で順に処理します。 |

既存のPull Requestやブランチからの開始、JiraやBacklogの直接読み込みはできません（[依頼の始め方と、扱わない範囲](docs/entry-points.md)）。

すでにプロトタイプを作ったアプリに導入する場合は、[AI Dark Factory導入ガイド](docs/prototype-to-production/README.md)から始めてください。

## 始める前に

| やりたいこと | 必要なもの |
| --- | --- |
| 概要を見る | GitとPython 3.12か3.14（ほかの版はサポート対象外） |
| アプリを分析する | サインイン済みのモデルCLIを1つ。Codex CLI 0.162.1（既定）、またはClaude Code 2.1.351以降の2.x |
| GitHub Issueを読み込む | サインイン済みの `gh` と、`origin` がIssueと同じ `github.com` のリポジトリを指すアプリ |
| プレビュー、検証、ローカル表示 | ローカルのDocker Engine、レシピ、レシピで指定した取得済みのイメージ |

対象のアプリは、コミットが1つ以上あるGitリポジトリに置いてください。認証情報らしいファイルがコミットされていると、分析は止まります（[対処方法](docs/runtime-controls.md#files-that-stop-source-analysis)）。

レシピを指定した場合、`factory start` はモデルを呼び出す前に対象コミットの容量を検査します。`factory issue` はレシピを指定し、かつ `--through` で `preview` 以降の工程を指定した場合にだけ検査します。`factory issue --through spec` では検査しません。

対象コミットの上限は **2,000ファイル、合計16 MiB** です。内容が同じでもパスごとに数えます。[レシピの事前検査](docs/operator-tools.md)は現在のコミットを調べ、未コミットの変更は含めません。[runの再開時](docs/runtime-controls.md#preview-snapshot-capacity)はそのrunに保存されたコミットを使います。

macOSとLinuxで動きます。WindowsではWSLを使います。ただし、0.15.0の動作を確認した環境はLinuxだけです。0.16.0、0.17.0、0.17.1、0.17.2、0.17.4の動作確認の結果は、まだ記録していません（[確認結果](docs/compatibility.md)、[対応環境](docs/runtime-controls.md#platforms)）。

## クイックスタート

リポジトリをcloneし、工程の一覧と必要なツールの状態を確認します。ここではモデルにデータを送りません。

`scripts/factory_doctor.py` と `scripts/factory_recipe_check.py` は、ソースのチェックアウト先か、0.17.4の各ZIPを展開したディレクトリの直下で実行できます。ZIPには導入後に使えるコピーも `plugins/factory/scripts/` に入ります。Gitからマーケットプレイス経由で直接導入した場合は、ソースのチェックアウト先にある2本を使います。

事前診断はDocker CLIを調べ、ローカルのデーモンに接続する場合があります。専用の隔離環境でのみ実行し、共有Macでは省いてください。

```sh
git clone https://github.com/yoshidashingo/dark-factory.git
cd dark-factory
python3 plugins/factory/bin/factory workflow
# 専用の隔離環境でのみ実行
python3 -I -S -B scripts/factory_doctor.py --json
```

次に、アプリを分析します。以下のコマンドはdark-factoryをcloneしたディレクトリで実行し、`--repo` に対象のアプリを指定します。

> **`--allow-model-data` は、モデルへのデータ送信に同意する指定です。** コミット済みのソースコード、Issueの本文、質問への回答などが送られることがあります。既定ではCodex CLIを使います。Claude Codeを使う場合は、`--allow-model-data` を付けるすべてのコマンドに `--agent-runtime claude-code` も付けてください。組織がClaude Codeのhookを管理している環境では、hookに送信内容が渡るおそれがあるため、Claude Codeを使わないでください。詳しくは[モデルの実行環境](docs/runtime-controls.md#agent-runtime)を参照してください。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --through graph --allow-model-data
```

定義、参照、依存関係をまとめたソースグラフを作って止まります。このとき、アプリのリポジトリに `codekb/graphs/graph.json` をステージします。出力された `run_id` を使って、グラフを検索できます。

```sh
python3 plugins/factory/bin/factory graph query \
  --repo /path/to/application --run RUN_ID checkout
```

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

- Python以外のコードは、ファイルが点になるだけで、依存の線はありません（[#134](https://github.com/yoshidashingo/dark-factory/issues/134)）。
- Pythonの定義と参照は、4,000文字以下のファイルからだけ取ります。`import` はそれより大きいファイルからも読みます。
- 上限は2,000ファイル、1ファイル1 MiB、合計16 MiB、線20,000本です。バイナリ、秘密情報らしいファイルなども除きます。
- 動的な呼び出しは解決できません。

`graph query` は、指定した語がパスか抜粋（先頭4,000文字まで）に含まれるファイルと、そのファイルにつながる線を返します。承認されたグラフは `codekb/graphs/graph.json` にステージします。CodeKBは別の仕組みで、`codekb draft` は `graph.json` を読みません。詳しくは[ソースグラフとツール](docs/source-tools.md)を参照してください。

## CodeKB

CodeKBは、1つのリポジトリを説明する9つのMarkdown文書です。各説明には、根拠のファイルと行が付きます（「該当なし」の項目は、代わりに確認した範囲を記録します）。`codekb/docs/` に保存します。通常のrunが自動で作ることはありません。

### 文書の種類

「主な使いどころ」は使い方の目安で、機能として決まっているものではありません。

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
python3 plugins/factory/bin/factory codekb draft \
  --repo /path/to/application --language ja --allow-model-data
python3 plugins/factory/bin/factory codekb show --repo /path/to/application --draft DRAFT_ID
python3 plugins/factory/bin/factory codekb save \
  --repo /path/to/application --draft DRAFT_ID --approve DIGEST
```

- `save` は本人が端末で実行し、確認コードを9回以上入力します。そのあとのコミットは自分で行います。
- runがCodeKBを読むのは `requirements` と `spec` だけで、合計48,000バイトまでです。`current` で、手元のクローンに承認の記録がある文書だけを使います。
- 読める量に上限があり、大きいリポジトリでは一部が未読になります。合格しても、誤りがないとは限りません。

**時間の目安**: 79ファイルの非公開TypeScriptリポジトリ1つを、Claude Code、`--parallel 3` で測ったときは、約34回のモデル呼び出しで約3時間13分でした。1回ずつの実測なので、ほかのリポジトリで同じになるとは限りません。`--max-minutes` で全体の時間を制限でき、中断しても同じコマンドで続けられます。

詳しくは[CodeKB](docs/codekb.md)を参照してください。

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

このため、下の設定例は**警告だけ**を出し、コミットやマージは止めません。作り直すのは、リリースなどの区切りにしてください。Dark Factoryにhookは同梱していないので、対象のアプリにコピーして使います。dark-factoryのcloneの場所は `DARK_FACTORY` で指定します（指定しなければ `$HOME/dark-factory`）。cloneが見つからない場合は何も表示しません。`python3` は3.11以降が必要で、状態を確認できないと `CodeKB: check_failed` と表示します。

<details>
<summary>1. 共通のスクリプト（下の3つが使います）</summary>

アプリの `scripts/codekb-status.sh` に保存します。

```sh
#!/bin/sh
# scripts/codekb-status.sh: CodeKBの確認が必要なときだけ1行表示する。失敗させない。
factory="${DARK_FACTORY:-$HOME/dark-factory}/plugins/factory/bin/factory"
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

モデルは呼ばず、認証情報も使いません。確認に失敗しても、チェックは失敗にしません。ソースを変えるプルリクエストには、ほぼ毎回警告が出ます。Dark Factoryの版はタグで固定しています。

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
          git clone --depth 1 --branch v0.17.1 \
            https://github.com/yoshidashingo/dark-factory.git "$RUNNER_TEMP/dark-factory" ||
            { echo "::warning::CodeKB: check_failed"; exit 0; }
          message="$(DARK_FACTORY="$RUNNER_TEMP/dark-factory" sh scripts/codekb-status.sh .)" ||
            message="CodeKB: check_failed"
          if [ -n "$message" ]; then echo "::warning::$message"; fi
```

</details>

## Issueからレポートまで

| 手順 | すること | できるもの |
| --- | --- | --- |
| 1 | レシピを用意する | プレビューと検査の方法を書いたJSON |
| 2 | 仕様を作る | レビュー済みの要件と仕様 |
| 3 | 実装する | 変更案の差分とリスク評価 |
| 4 | 高リスクの変更を承認する（必要な場合だけ） | 人のロールバック承認 |
| 5 | プレビュー、検証、報告まで進める | レビュー用ブランチとレポート |
| 6 | 結果を確認する | 採用するかどうかの判断 |

### 1. レシピを用意する

アプリのリポジトリの外に置きます。`static`、`acceptance`、`red_team` の検査が必要です。ソースにある `examples/cli-preview-recipe.json` はdark-factory自身をテストする例なので、対象のアプリに合わせて書き換えてください。ZIPには `examples/` と上記2本以外の `scripts/` のツールは含まれません。

通常の文書だけの変更を除き、`acceptance` の検査には、影響するすべてのファイルを `regression_paths` に正確なパスで列挙します（ワイルドカードは使えません）。変更したコードに依存するファイルも含みます。不足があるとプレビューの前で止まり、レシピを直して新しいrunを始める必要があります。次のコマンドではこの不足を検出できません。書き方は[受け入れ確認と影響範囲](docs/change-risk.md)を参照してください。

```sh
python3 -I -S -B scripts/factory_recipe_check.py \
  --repo /path/to/application --recipe /path/to/recipe.json
```

### 2. 仕様を作る

レシピはこの時点で指定します。レシピなしで仕様がゲートを通過したrunは、プレビューへ進めません。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --issue "owner/repository#123" \
  --recipe /path/to/recipe.json --through spec --allow-model-data
```

クイックスタートのrunを続ける場合は、`start` の代わりに `issue --run RUN_ID` を使います。Issueは正確なURLでも指定できます。`origin` のリポジトリにあるIssueなら `#123` でも構いません。

担当エージェントと独立レビュアーの両方が `adopt`（採用）と判定しなければ、runは止まります。Factoryが読むのは、指定したIssueと、選んだコメントだけです。JiraやBacklogは直接読めません。Issueに内容を転記する前に公開範囲を確認し、共有してよい内容だけを書いてください。詳しくは[Issue受付](docs/issue-intake.md)を参照してください。

### 3. 実装する

仕様の結果を確認してから、`--issue` を付けずに同じrunを続けます。変更案の差分とリスク評価ができます。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through implement --allow-model-data
```

### 4. 高リスクの変更を承認する

`status` にロールバック承認が必要と表示された場合だけ行います。人が自分の端末で実行し、表示されたコードを入力してください。ロールバック計画に書く内容は[変更リスク](docs/change-risk.md)を参照してください。`recipe_required` とだけ表示された場合は、レシピを指定する手順5へ進んでください。

```sh
cat /path/to/rollback-plan.txt | python3 plugins/factory/bin/factory approval approve \
  --repo /path/to/application --run RUN_ID --stage implement \
  --recipe /path/to/recipe.json --rollback-plan -
```

### 5. プレビュー、検証、報告まで進める

レビュー用ブランチを作り、レシピの検査をDockerで実行して、レポートを書き出します。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through report --allow-model-data
```

### 6. 結果を確認する

レポートの場所は、`status` の `report_path` に表示されます。`serve` は手元のコンピューターからだけ見られるプレビューを開き、既定では1時間で終了します。

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
git -C /path/to/application show factory/RUN_ID
python3 plugins/factory/bin/factory serve \
  --repo /path/to/application --run RUN_ID --recipe /path/to/recipe.json
```

レビューに合格した結果を直したい場合は、Issueを修正して新しいrunを始めてください。

## Claude CodeやCodexから使う

使うクライアントに、GitHubのリポジトリを登録します。以降の新しい版は、更新コマンドだけで入ります。`main` ブランチを追うため、最新のリリースより新しい変更が入ることがあります。

**Claude Code**

インストール:

```sh
claude plugin marketplace add https://github.com/yoshidashingo/dark-factory.git --scope user
claude plugin install factory@dark-factory --scope user --yes
```

更新:

```sh
claude plugin marketplace update dark-factory
claude plugin update factory@dark-factory --scope user
```

Claude Codeの更新コマンドは、版番号が変わったときだけプラグインを入れ替えます。版番号が同じまま `main` に入った変更を取り込むには、まず `claude plugin marketplace update dark-factory` を実行し、次に `claude plugin uninstall factory@dark-factory --scope user` を実行してから、`claude plugin install` のコマンドをもう一度実行します。

**Codex**

インストール:

```sh
codex plugin marketplace add https://github.com/yoshidashingo/dark-factory.git
codex plugin add factory@dark-factory
```

更新:

```sh
codex plugin marketplace upgrade dark-factory
codex plugin add factory@dark-factory
```

インストールや更新のあとは、実行中のセッションを再起動してください。

**ローカルのフォルダーから切り替える場合:** 先に `claude plugin marketplace remove dark-factory`（プラグインもアンインストールされます）または `codex plugin marketplace remove dark-factory` で以前の登録を削除してから、インストールのコマンドを実行します。

**ローカルのcloneや、展開したリリースZIPを使う場合:** そのフォルダーで、URLの代わりに `"$PWD"` を指定してインストールすることもできます。ZIPは、使うクライアント用のもの（`-claude-code.zip` または `-codex.zip`）を選びます。更新するときは、先にフォルダーを新しくしてから（`git pull`、または中身を新しいZIPのものに置き換える）、更新コマンドを実行します。Codexで実行するのは `codex plugin add factory@dark-factory` だけです。

アプリのリポジトリを開き、普段の言葉で依頼します。どちらのクライアントでも、Claude Codeでの実行を指定しない限り、各工程はCodex CLIで動きます。

<details>
<summary>使えるスキルと依頼の例</summary>

| スキル | 依頼の例 |
| --- | --- |
| `factory:start` | このアプリをIssueなしで分析し、ソースグラフができたら止めてください。 |
| `factory:issue` | `owner/repository#123` をrun `RUN_ID` に紐付け、要件まで進めてください。 |
| `factory:status` | run `RUN_ID` が止まった理由と、次にすることを教えてください。 |
| `factory:stage` | run `RUN_ID` の `spec` 工程だけを実行してください。 |
| `factory:graph` | run `RUN_ID` で `checkout` に関係するファイルを探してください。 |
| `factory:serve` | run `RUN_ID` の検証済みプレビューを開いてください。 |
| `factory:issue-refine` | この依頼を、依存関係のある小さなIssueの案に分けてください。 |
| `factory:knowledge-update` | この資料からドメイン知識の案を作ってください。 |

</details>

## OpenCode

**0.17.4候補の審査時点では、OpenCode v2.7.0の実CLIでの導入・更新・スキル呼び出しは未確認です。**

[OpenCode v2.7.0](https://github.com/anomalyco/opencode/releases/tag/v2.7.0)向けに、8つの[ローカルスキル](https://opencode.ai/docs/skills/)とFactory CLIを配布します。モデルを使う工程の実行先はCodex CLIまたはClaude Codeです。`.agents/skills` や `.claude/skills` にある互換スキルをOpenCodeが見つけただけでは、この版のFactoryを導入したことにはなりません。

1. [配布物の確認・導入手順](docs/packaging.md#install-the-opencode-package)に従い、`factory-0.17.4-opencode.zip` と付属のprovenanceを信頼できるリリースの版・コミット・SHA-256と照合します。対象アプリの外に、版ごとに空のディレクトリを用意して展開します。
2. OpenCodeの `opencode.json` または `opencode.jsonc` の `skills` 配列に、展開先の `plugins/factory/skills` の**絶対パス**を1件だけ追加します。既存の設定を残してください。ローカルZIPには `opencode plugin add` や `plugin update` は使いません。
3. OpenCodeを再起動し、8つのIDがこの導入先を指すことを確認します。信頼できるプロジェクトで、既存のrun IDを指定して `@factory-status` に状態確認を依頼できます。上の表のほかのスキルも `factory:` を `@factory-` に置き換えて呼べます。
4. 更新時は新版を確認して別のディレクトリに展開し、該当する設定1件だけを差し替えます。再起動後に読込先を再確認してください。旧版のフォルダーを残しておけば、設定を戻して切り戻せます。

## runが止まったら

まず `status` を確認します。`stop_gate.reason` に止まった理由が出ます。`next_action`（`stop_gate` の中か、出力の最上位）がある場合は、下の表より優先して従ってください。`status` は状態を読むだけで、runの再開や承認はしません。

| 状況 | すること |
| --- | --- |
| **レビューの回答を読み切れなかった**（`guidance_code` が `review_unread`） | 再試行や `issue-release` をせず、runは止めたままにします。判定が `BLOCK` だった可能性があります。新しいrunは、この判定も未解決の指摘も引き継がないため、安全な復旧にはなりません（[詳細](docs/runtime-controls.md#retry-reviews)）。 |
| **質問への回答を待っている** | 人が自分の端末で回答してから、同じrunを元の範囲で再開します（下記）。 |
| **レビューが `BLOCK` になった** | 原因を直してから、条件を確認してその工程を再実行します（下記）。 |
| **Issueが `hold`（保留）になった** | 人が `issue-release` で解除し、そのあと改めて判定を依頼します。解除だけでは先へ進みません（[Issue受付](docs/issue-intake.md)）。 |
| **アプリのコミットが進んだ** | runの対象は開始時のコミットのままです。新しいコミットを対象にするには、新しいrunを始めてください。 |

### 質問に回答して再開する

- `clarify show` で質問を確認し、`clarify answer` で回答します（[要件の確認と再開](docs/clarification.md)）。
- 元が単独の `stage requirements` だった場合は、同じrunでその工程だけを再実行します。
- それ以外は `start --run RUN_ID` を使います。`--through` は元の値に揃え、指定していなかった場合は省略します。`--issue` は付けません。
- `--recipe`、`--self-host-grant`、`--agent-runtime` は元の指定に揃えます。`--allow-model-data` は、すでにある同意が同じ操作を対象にする場合だけ付けます。
- 質問は1回のrunで最大6問です。選択肢と推奨案を添えて、1問ずつ尋ねます。軽微な曖昧さは仮定として記録しますが、曖昧さをすべて検出できるとは限りません。

### `BLOCK` のあとに再実行する

`--retry-reason` は `start` ではなく `stage` に付けます。

```sh
python3 plugins/factory/bin/factory stage STAGE \
  --repo /path/to/application --run RUN_ID \
  --retry-reason review_feedback_applied --allow-model-data
```

- レシピなど、元の指定も付けてください。
- 理由は固定の値から選びます。`status` の `stages.STAGE.history` で最後の `blocked` を見て、`feedback_ids` か `failed_check_ids` にIDがあれば `review_feedback_applied`、どちらもなければ `independent_evidence_added` を使います。
- 成果物が `BLOCK` されたものと同じままなら、再レビューされずに止まります。理由の指定がない、または合わない場合も止まります。
- 1つの工程を試せるのは、1回のrunで3回までです。上のように止まった場合も1回に数えます。
- レポートは保存済みの記録から作るため、通常は内容が変わりません。再実行の前に[再試行の条件](docs/runtime-controls.md#timeouts-attempts-and-progress)を確認してください。
- 次のレビュアーが、以前の `BLOCK` と、IDが記録された指摘をすべて解消済みと判定するまで、先へ進めません。[IDが記録されない指摘](docs/runtime-controls.md#retry-reviews)もあります。

<details>
<summary><code>status.acceptance_mapping</code> の読み方</summary>

各要件をどのテストで確かめるかが分かります。

| 状態 | 意味 |
| --- | --- |
| `approved` | 承認済み |
| `proposed` | 仕様が `BLOCK` になった未承認の案 |
| `unevaluated` | レシピがないなどの理由で未評価 |
| `unavailable` | 表示不可。理由は `reason` を参照 |

</details>

### エラーと停止理由の一覧

<details>
<summary>表示されるコードと対処</summary>

主なコードを載せています。コマンドのエラーは `reason_code` か `error`、runの停止は `status` の `stop_gate.reason` に出ます。出力に `next_action` があれば、それに従ってください。

| コード | 意味と対処 |
| --- | --- |
| `storage_migration_required` | 0.17.0以前の保存先がある。`factory storage migrate --repo <アプリ>` を実行する |
| `snapshot_capacity_exceeded` | 追跡ファイルが2,000個か16 MiBを超えた。減らしてから新しいrunを始める（[#164](https://github.com/yoshidashingo/dark-factory/issues/164)） |
| `sensitive_path` | 認証情報らしいファイルがコミットされている（[対処方法](docs/runtime-controls.md#files-that-stop-source-analysis)） |
| `unborn_branch` | 現在のブランチにコミットがない。コミットのあるブランチに切り替える |
| `unsupported_platform` | macOS、Linux、WSL以外で実行した |
| `agent_runtime_unavailable` | モデルのCLIを使えない。版、サインイン、接続を確認する（[#155](https://github.com/yoshidashingo/dark-factory/issues/155)） |
| `recipe_required` / `recipe_invalid` | レシピがない、または受け付けられない。`recipe_error` を確認して直す。新しい `start` では `reason_code` が `run_not_created`、`next_action` が `correct_recipe_then_retry_start` になる |
| `issue_scope_incomplete` | Issueで宣言した範囲のファイルを渡しきれない。宣言を直すか、Issueを分ける |
| `review_blocked` / `spec_review_blocked` | レビューが不合格。原因を直してから[工程を再実行](#block-のあとに再実行する)する |
| `clarification_required` | 質問に回答する |
| `operator_approval_required` / `change_risk_approval_required` | 人の承認が必要 |
| `change_risk_coverage_unresolved` | 影響範囲を解析しきれない。承認では越えられないので、原因を直して新しいrunを始める |
| `stage_running` / `stage_lease_expired` | 実行中、または実行していたプロセスが止まった。終了を確認してから再実行する |
| `human_confirmation_required` | `codekb save`、`domain apply`、`interventions`、`improvement` は本人が対話できる端末で実行する。`approval`、`expectations`、`clarify answer`、`issue-release`、`queue abandon` では、`error` が `operation_failed`、`error_type` が `HumanConfirmationError` になる |

`codekb` のコマンドの `reason_code`:

| コード | 意味と対処 |
| --- | --- |
| `model_timeout` | 1回の呼び出しが時間切れ。`--agent-timeout` を延ばして同じコマンドを実行する |
| `time_limit_reached` | `--max-minutes` に達した。`stopped` の行の指示に従う |
| `source_changed` / `store_changed` | 下書きのあとでソースか保存済み文書が変わった。下書きを作り直す |
| `draft_already_running` | 同じ下書きがほかで実行中 |
| `review_unread` | レビューの判定を確認できない。[停止を回避しない](docs/codekb.md#作成とレビュー) |
| `save_interrupted` | 保存が途中で止まった（[復旧手順](docs/codekb.md#保存の仕組み)） |
| `uncommitted_deletion` | 9文書の削除がステージされたまま。コミットするか戻す |
| `private_storage_unsafe` | 非公開フォルダーの権限やリンクが不正。権限を直す |

</details>

## 安全と承認

- **独立レビュー**: すべての工程の結果を、作成者とは別のレビュアーが評価します。次の工程へ進む前に、必要な検査も実行します。
- **人の承認**: 工程の承認、`hold` の解除、質問への回答、知識の保存などでは、本人の端末に表示される一度限りのコードを入力します。これは手続き上の統制で、認証ではありません。擬似端末を操作するプロセスなら回答できてしまうため、エージェントには実行させないでください。
- **変更リスク**: 中リスク以上では、影響するすべてのファイルに受け入れテストを対応付ける必要があります。高リスクでは、さらに独立レビュー2件の合格とロールバック承認が必要です。支払い、認証、データベース、テスト、検査やCIの設定、エージェント向け指示書の変更は高リスクです。`unknown`（不明）の場合はプレビューの前で止まり、承認しても先へ進めません。リスクは目安となる規則で判定するため、低い判定でも安全とは限りません（[変更リスク](docs/change-risk.md)）。
- **モデルのツール**: Codexでは、禁止したツールが無効になっていることを確かめてからデータを送ります。Claude Codeでは、ツールなしの実行を指定し、ツールが使われていれば応答を拒否します。
- **認証情報**: 検出できるのは一般的な形式だけです。秘密情報を漏れなく探す検査ではありません。
- **Docker**: プレビューは、ネットワークを使わず、root以外のユーザーで、読み取り専用のコピーを使って実行します。Factoryがイメージを取得したり、リモートのDockerに接続したりすることはありません。

## コマンド一覧

<details>
<summary><code>factory</code> のサブコマンド</summary>

`python3 plugins/factory/bin/factory <コマンド> --help` で引数を確認できます。

| コマンド | すること |
| --- | --- |
| `workflow` | 工程とゲートの定義を表示する |
| `start` | runを作成または再開して、指定の工程まで進める |
| `stage` | 1つの工程だけを実行する |
| `issue` / `issue-release` | runにIssueを結び付ける / Issueの保留を解除する |
| `status` | runの状態を表示する |
| `clarify` | 要件の質問を表示し、回答する |
| `approval` / `expectations` | 人の承認 / 実装前の期待値の固定 |
| `requirement-evidence` | `BLOCK` になった試行の要件案を読む |
| `serve` | 検証済みのプレビューを開く |
| `graph` | ソースグラフの検索、書き出し、公開 |
| `codekb` | CodeKBの下書き、表示、保存、鮮度の確認、検査 |
| `domain` | ドメイン知識の管理とIssueの分割案 |
| `queue` | 複数のIssueを順に処理する |
| `assets` | コミットしたメタデータの参照と公開 |
| `storage` | 以前の保存先からの移行 |
| `interventions` / `retrospective` / `improvement` | 人の操作の記録、振り返り、改善候補 |
| `delivery` | 受け渡しの受領記録 |
| `self-host` | 自己ホスト用runnerの確認 |

</details>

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
python3 plugins/factory/bin/factory assets show --repo /path/to/application --term src
```

0.17.0以前の保存先（`.dark-factory/` と Gitディレクトリの `dark-factory/`）があるリポジトリでは、最初に一度 `factory storage migrate --repo /path/to/application` を実行してください。`git clean -fdx` は非公開の記録を削除します。詳しくは[互換性](docs/compatibility.md#保存先の統合0171)を参照してください。

## その他の機能

- [ドメイン知識](docs/domain-workflow.md): 根拠のある用語や規則を保存し、依頼を依存関係のあるIssueの案に分けます。GitHubには何も作りません。
- [CodeKB](#codekb): リポジトリを説明する文書を作り、レビューして保存します。
- [ローカルのキュー](docs/issue-intake.md#automatic-dispatch): 複数のIssueを依存関係の順に処理します。止まったrunは確認のために保留し、関係のないIssueの処理は続けます。モデルへの送信の同意と人の承認は、通常どおり必要です。

## コードの場所

| 場所 | 内容 |
| --- | --- |
| [`plugins/factory/factory/`](plugins/factory/factory) | 本体のPythonパッケージ |
| [`plugins/factory/bin/factory`](plugins/factory/bin/factory) | コマンドラインの入口 |
| [`plugins/factory/skills/`](plugins/factory/skills) | Claude CodeとCodexから使うスキル。OpenCode用スキルの生成元 |
| [`scripts/`](scripts) | 事前診断、レシピ確認、配布物の作成などの補助ツール |
| [`tests/`](tests) | テスト |
| [`formal/`](formal) | Leanのモデルと証明 |
| [`examples/`](examples) | レシピの例 |
| [`docs/`](docs) | ガイド |

コードを読み始めるなら、次のファイルが手がかりになります（いずれも `plugins/factory/factory/` にあります）。

| 知りたいこと | ファイル |
| --- | --- |
| コマンドと引数 | [`cli.py`](plugins/factory/factory/cli.py) |
| 工程とゲートの進み方 | [`workflow.py`](plugins/factory/factory/workflow.py) |
| runの状態の保存 | [`state.py`](plugins/factory/factory/state.py) |
| モデルの呼び出し | [`agents.py`](plugins/factory/factory/agents.py) |
| ソースの読み取りとグラフ | [`sources.py`](plugins/factory/factory/sources.py)、[`knowledge.py`](plugins/factory/factory/knowledge.py) |
| 変更リスクの判定 | [`risk.py`](plugins/factory/factory/risk.py) |
| レビュー用ブランチの作成 | [`branch.py`](plugins/factory/factory/branch.py) |
| Dockerでのプレビュー | [`preview.py`](plugins/factory/factory/preview.py) |

## ガイド

ガイドの多くは日本語です。英語のものには**（英語）**と付けています。

### はじめて使う

| ガイド | 内容 |
| --- | --- |
| [依頼の始め方](docs/entry-points.md) | 依頼の種類ごとの入口と、扱わない範囲 |
| [AI Dark Factory導入ガイド](docs/prototype-to-production/README.md) | プロトタイプで作ったアプリに導入する手順 |

### 計画と受付

| ガイド | 内容 |
| --- | --- |
| [ソースグラフとツール](docs/source-tools.md)（英語） | 固定したコミットの読み取り、影響の確認、知識の記録 |
| [Issue受付](docs/issue-intake.md)（英語） | 採用・保留・却下の判定と、ローカルのキュー |
| [要件の確認と再開](docs/clarification.md) | 質問への答え方と再開 |
| [業務ルール](docs/business-rules.md) | 型付きの業務ルールの承認と検査 |
| [根拠情報の事前取得](docs/evidence-learning.md)（英語） | 分析レビューに先に渡すファイルの学習 |
| [CodeKB](docs/codekb.md) | リポジトリを説明する文書 |

### 運用と受け渡し

| ガイド | 内容 |
| --- | --- |
| [運用コマンド](docs/operator-tools.md) | 事前診断、runの一覧、メトリクス |
| [実行時の制御](docs/runtime-controls.md)（英語） | 制限時間、再試行、実行環境、プレビュー |
| [変更リスクとゲート](docs/change-risk.md) | リスク帯と追加の条件 |
| [受け入れの根拠](docs/acceptance-evidence.md) | 条件ごとの確認状況と、事前に決める期待値 |
| [受け渡し記録](docs/delivery.md)（英語） | 検証の受領記録と、オフラインのDraft PR計画 |
| [runの振り返りと改善候補](docs/run-review.md) | 人の操作の記録と振り返り |
| [追跡の照会](docs/traceability.md) | 要求、業務知識、実装の対応をたどる |
| [自己ホスト運用](docs/self-hosting.md) | dark-factory自身の変更候補を作る |
| [自己ホスト移行](docs/self-host-migration.md) | 自己ホストの候補を独立検証して昇格する |

### 検証と配布

| ガイド | 内容 |
| --- | --- |
| [検証範囲](docs/verification.md) | 過去の版の検証記録 |
| [ローカルCIの契約](docs/local-ci-contract.md) | 同じ検証を手元で再現する |
| [評価用コーパス](docs/evaluation.md) | 固定した小さな変更例による評価 |
| [Leanモデルの境界](docs/lean.md) | 形式化した範囲（Lean 4.31.0が必要） |
| [Issue別の実装対応](docs/issue-coverage.md) | Issueごとのファイルとテストの索引 |
| [互換性の確認結果](docs/compatibility.md) | 導入と更新を確かめた環境 |
| [配布物の作成](docs/packaging.md)（英語） | 配布ZIPの作り方 |
| [版管理](docs/release-versioning.md)（英語） | 版番号と配布物の来歴 |

## ライセンス

AI Dark Factoryは[MITライセンス](LICENSE)で公開しています。
