<h1 align="center">dark-factory</h1>

<p align="center">
GitHub Issueからローカルのレビュー用ブランチと検証レポートを作るAIソフトウェアファクトリーです。
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

## ドメイン知識と Issue の具体化

[ドメインワークフロー](docs/domain-workflow.md)で根拠付き知識の提案と承認、依頼の質問・依存関係付き分割を行います。リモートの Issue は作成しません。

リポジトリを説明する文書の検査と、最新かどうかの確認は[CodeKBの説明](docs/codekb.md)を参照してください。作成、独立レビュー、保存もコマンドで行えます。保存には本人の承認が必要です。

## インストールして試す

macOSまたはLinuxにGitとPython 3.11以降を用意し（Windowsでは WSL を使います。[対応環境](docs/runtime-controls.md#platforms)）、公開リポジトリをcloneします。

```sh
git clone https://github.com/yoshidashingo/dark-factory.git
cd dark-factory
python3 --version
git --version
```

まず読み取り専用のworkflow概要を確認します。工程とゲートを表示し、対象アプリケーションのリポジトリ、実行状態、エージェント、GitHub、Dockerにはアクセスしません。

```sh
python3 plugins/factory/bin/factory workflow
```

### リポジトリに残る知識

承認済みの graph、issue、知識のメタデータはアプリのリポジトリにステージします。自動 commit・push は行いません。ローカル run や非公開ストアなしで、コミット済みの情報を確認できます。

```sh
python3 plugins/factory/bin/factory assets show --repo /path/to/application --term src
python3 plugins/factory/bin/factory assets show --repo /path/to/application --issue-number 123
python3 plugins/factory/bin/factory assets show --repo /path/to/application --system example-service
```

表示は情報参照専用で、実行の承認には使えません。新しい clone でも過去のメタデータを保持して新たな承認を追加でき、実行権限は引き継ぎません。

Claude Code、Codex、またはその両方から `factory:start` を使う場合は、利用するクライアントにこのローカルcheckoutを登録します。

**Codex**

```sh
codex plugin marketplace add "$PWD"
codex plugin add factory@dark-factory
```

**Claude Code**

```sh
claude plugin marketplace add "$PWD" --scope user
claude plugin install factory@dark-factory --scope user --yes
```

変更対象のアプリケーションを開き、次の依頼から1つ選びます。

- `factory:start` このアプリをIssueなしで分析し、ソースグラフまで作成して停止してください。
- `factory:start` GitHub Issue `owner/repository#123` をもとに要件整理まで進めてください。
- `factory:issue` GitHub Issue `owner/repository#123` を待機中のrun `RUN_ID` に紐付け、要件整理まで再開してください。

モデルを使う工程は、工程データをモデルへ送ることに明示的な同意を得てから実行します。
どちらのクライアントでも、既定ではCodex CLI 0.162.1でモデルを実行します。
Codexの代わりにヘッドレスのClaude Code（`claude -p`）で実行する場合は、その旨を依頼するか `--agent-runtime claude-code` を付けます。この場合、Codexは不要です。詳細は[実行環境の制御](docs/runtime-controls.md#agent-runtime)を参照してください。

## 開始方法を選ぶ

上のプラグインへの自然文依頼と以下のCLIコマンドから、方法を1つ選びます。
CLIコマンドはdark-factoryをcloneしたルートで実行し、`--repo` には対象アプリのcheckoutを指定します。
`RUN_ID` はコマンドが返す `run_id` に置き換えてください。

### Issueなしで開始

`start` はアプリを分析してソースグラフを作成し、要件整理の前で停止します。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --through graph \
  --allow-model-data
```

### GitHub Issueから開始

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

Issueは `owner/repository#123`、`https://github.com/owner/repository/issues/123` のような正確なURL、または対象リポジトリの `origin` にある `#123` / `123` で指定できます。
実際のIssue取得は `github.com` のみ対応し、`origin` と参照先リポジトリが一致して `gh` が認証済みである必要があります。
Factoryが読むのは指定したIssueと選択したコメントです。
GitHubへの書き込みや外部レビュー環境への配備は行いません。
JiraやBacklogは直接読めません。
転記前に対象アプリのIssue公開範囲を確認し、共有可能な要件と受け入れ条件だけをGitHub Issueに転記してください。
詳しくは[Issue受付](docs/issue-intake.md)を参照してください。

Issueのトリアージは読み取り専用です。担当エージェントと独立レビュアーの両方が `adopt` と判定した場合に要件整理へ進みます。`hold`、`reject`、レビューの欠落・不一致では停止します。

### 待機中のrunにIssueを後付け

`--through` を省略するとIssueの紐付けだけを行います。`--through requirements --allow-model-data` を加えると、そのコマンド内で要件段階まで再開します。

```sh
python3 plugins/factory/bin/factory issue \
  --repo /path/to/application \
  --run RUN_ID \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

### 質問への回答と再開

Factoryは検出した重要な曖昧さについて、選択肢と推奨案を添えて一度に1問ずつ、1 runにつき最大6問まで確認します。
軽微な曖昧さは仮定として記録します。
曖昧さをすべて検出できるとは限りません。
回答後は同じrunを同じ `--through` で再開し、Issueは再指定しません。
詳しくは[要件の確認と再開](docs/clarification.md)を参照してください。

### 実装前に停止

仕様まで確認するには `--through spec` を指定します。
プレビューと検証には、アプリケーションのリポジトリ外に置いた運用者作成のレシピが必要です。
検査を仕様に含めるには、仕様段階より前にレシピを指定してください。
レシピなしではテスト対応表が未評価になり、仕様後に追加する場合は新しいrunが必要です。
詳しくは[実行環境の制御](docs/runtime-controls.md)を参照してください。

仕様のゲート通過後は、次のコマンドで同じrunの実装へ進めます。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --run RUN_ID \
  --through implement \
  --allow-model-data
```

レシピを紐付けている場合は同じ `--recipe /path/to/recipe.json` も指定します。
実装は変更案とリスク評価を作成します。
ローカルのレビュー用ブランチは `preview` が作成します。

runの状態確認だけを行う場合は次を使います。再開や承認は行いません。

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
```

## runの途中で使う依頼

runを作るのは `factory:start`（と `analyze` 工程だけを実行する `factory:stage`）で、`factory:issue` は既存のrunにIssueを紐付けます。既存のrunには、途中で次のプラグイン依頼も使えます。
どの依頼もrunのゲートを迂回しません。停止や失敗の際に汎用的なエラーしか返らない場合があるため、`factory:status` で停止ゲートと次の対応（ある場合）を確認してください。

- `factory:status` run `RUN_ID` の状態と、停止ゲートと次の対応があればそれも確認してください。
- `factory:stage` run `RUN_ID` の `spec` 工程だけを実行してください。
- `factory:graph` run `RUN_ID` のソースグラフから `checkout` に関係するファイルと根拠を探してください。
- `factory:serve` run `RUN_ID` の検証済みプレビューをローカルで開いてください。

`status` は読み取り専用で、再開や承認は行いません。成果物の本文やIssue本文は表示しません。
`stage` は工程を1つだけ実行し、工程の順序と独立レビューはCLIが強制します。
前回の試行が `BLOCK` だった工程を成果物を変えて再実行する場合は、`--retry-reason` に理由コードを指定します。
`graph` はコミット済みのファイルだけを根拠として返します。レビュー済みのグラフはJSONで出力することもできます。
`serve` は承認済みのレシピが必要で、ループバックアドレスだけで読み取り専用のプレビューを起動します。
CLIで実行する場合の例は[実行環境の制御](docs/runtime-controls.md)を参照してください。

## 開発の流れ

```mermaid
flowchart TB
  subgraph plan[計画]
    direction LR
    A[分析] --> G[ソースグラフ] -->|Issue 採用| R[要件] --> S[仕様]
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

| 工程 | 成果物 |
| --- | --- |
| 分析とソースグラフ | 固定したコミットから定義、参照、依存関係をたどった結果 |
| 要件 | 要件と受け入れ基準。重要な判断が必要な場合は推奨案を添えた質問を1問ずつ提示 |
| 仕様 | 要求、受け入れ基準、テストの対応表 |
| 実装 | 変更案の差分と変更リスクの評価 |
| プレビュー | 運用者レシピを使ったローカルのレビュー用ブランチとDocker上のプレビュー |
| 検証 | 同じレシピで実行したテスト結果 |
| 報告 | 実行状態、レビュー結果、検査結果 |

各工程の成果物は独立レビュアーが確認し、必要な検査を行います。
人の承認が必要な操作は、明示的な承認を得てから進めます。
工程の承認（`approval approve`）、Issue HOLDの解除、確認質問への回答、ドメイン知識の保存は、本人の対話端末に表示される一度限りのコードの入力を求めるため、モデルが操作するクライアントからは完了できません。これは手続き上の統制であり認証ではありません。擬似端末を意図的に操作するプロセスは回答できる可能性があります（[実行時の統制](docs/runtime-controls.md)を参照）。
高リスクまたは不明な変更には、独立レビュー2件の合格とロールバック承認が必要です。テスト、検査設定、[対象一覧](docs/change-risk.md)にあるCI設定と、`SKILL.md`などのエージェント向け指示書を変える変更も高リスクとして扱います。
レビューでBLOCKされた工程を再試行するときは、次のレビュアーが前回の指摘を1件ずつ解消済みか判定しないとPASSになりません。
中リスク、高リスク、またはリスク不明の変更では、影響するファイルと受け入れテストの対応付けが必要です。
レビューや検査にも見落としはあり得ます。
想定動作は現場の具体例を使って人が確認してください。

## 状態表示と次の対応

`status.acceptance_mapping` に要求とテストの対応、計画の状態、識別値が表示されます。`plan_status` が `bound` の場合、仕様と検証で同じ計画を使います。`plan_sha256` は要求、受け入れ基準、テストIDから作る計画の識別値です。

| 対応状態 | 意味と対応 |
| --- | --- |
| `approved` | 対応表は承認済みです |
| `proposed` | 仕様がBLOCKされた際の未承認案で、指摘を解消して仕様を再評価します |
| `unevaluated` | 要求とテストの対応表は未評価です |
| `unavailable` | 保存済みの理由を確認し、`stop_gate.next_action` がある場合だけその操作を行います |

状態に `stop_gate` が含まれる場合、`reason` に停止理由が表示されます。`next_action` は記録されている場合だけ実行してください。状態表示だけで実行を再開したり、承認したりすることはありません。

## ローカルの Issue キュー

`factory queue add` で Issue を登録し、`factory queue list` で確認できます。 `factory queue run --allow-model-data` で有限件を実行します。モデル送信への明示同意と通常の人の承認が必要です。停止した案件は保留し、独立した案件を続行できます。詳しくは[キューの手引き](docs/issue-intake.md#automatic-dispatch)を参照してください。

## 実行環境

| 操作 | 必要な環境 |
| --- | --- |
| モデルを使う工程 | Codex CLI 0.162.1（既定）、または `--agent-runtime claude-code` を付けてClaude Code 2.1.351以降の2.x |
| GitHub Issueの読み取り | 認証済み `gh`。Issueとコメントは読み取り専用 |
| プレビュー、検証、ローカル表示 | ローカルDocker Engineとレシピで指定した既存イメージ |
| 形式検査 | Lean 4.31.0 |
| Claude Codeプラグインの導入または起動確認 | Claude Code CLI |

Factoryはモデルに要求を送る前に禁止された機能が無効であることを確認します。`--allow-model-data` は利用者の明示的な同意を得てから指定します。Factoryは応答に含まれるモデル名と推論の強さだけを記録します。

運用者が検証手順を定めたレシピは対象アプリケーションのリポジトリ外に置き、プレビュー、検証、ローカル表示で共通して使います。Docker上のプレビューはネットワークを無効にし、読み取り専用の複製を一般ユーザー権限で実行します。Factoryはイメージを取得せず、リモートDockerにも接続しません。

## ガイド

[プロトタイプから本番への移行ガイド](docs/prototype-to-production/README.md)

| 計画と受付 | 運用と受け渡し | 検証と配布 |
| --- | --- | --- |
| [ソースグラフと編集](docs/source-tools.md) | [運用コマンド](docs/operator-tools.md) | [評価用コーパス](docs/evaluation.md) |
| [Issue受付](docs/issue-intake.md) | [実行環境の制御](docs/runtime-controls.md) | [Issue別の実装対応](docs/issue-coverage.md) |
| [要件確認と再開](docs/clarification.md) | [自己ホスト運用](docs/self-hosting.md) | [検証範囲](docs/verification.md) |
| [業務ルール](docs/business-rules.md) | [自己ホスト移行](docs/self-host-migration.md) | [Leanモデルの境界](docs/lean.md) |
| [根拠情報の事前取得](docs/evidence-learning.md) | [受け渡し記録](docs/delivery.md) | [配布物の作成](docs/packaging.md) |
| [変更リスクの追加条件](docs/change-risk.md) | [ローカルCIの契約](docs/local-ci-contract.md) | [版管理](docs/release-versioning.md) |
| [受け入れの根拠](docs/acceptance-evidence.md) | [追跡の照会](docs/traceability.md) | [runの振り返りと改善候補](docs/run-review.md) |
| [CodeKB](docs/codekb.md) | [入口の分類](docs/entry-points.md) | [互換性の確認結果](docs/compatibility.md) |
