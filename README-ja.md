<h1 align="center">dark-factory</h1>

<p align="center">
GitHub Issueからローカルのレビュー用ブランチと検証レポートを作るAIソフトウェアファクトリーです。
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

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

Issueを指定した場合は担当エージェントと独立レビュアーの両方が採用と判定したときに要件整理へ進みます。
Issueを指定しない場合、`start` は `analyze` と `graph` を実行し、要件整理の前で停止します。

| 工程 | 成果物 |
| --- | --- |
| 分析とソースグラフ | 固定したコミットから定義、参照、依存関係をたどった結果 |
| 要件 | 要件と受け入れ基準を整理し、判断が必要な場合は根拠と推奨案を添えた質問を一度に1問提示します |
| 仕様 | 要求、受け入れ基準、テストの対応表 |
| 実装 | ローカルのレビュー用ブランチ、差分、変更リスクの評価 |
| プレビューと検証 | 同じレシピで実行したDocker上のプレビューとテスト結果 |
| 報告 | 実行状態、レビュー結果、検査結果 |

各工程の成果物は独立レビュアーが確認し、必要な検査を行います。
人の承認が必要な操作は、明示的な承認を得てから進めます。
高リスクまたは不明な変更には、独立レビュー2件の合格とロールバック承認が必要です。
中リスク、高リスク、またはリスク不明の変更では、影響するファイルと受け入れテストの対応付けが必要です。

## ローカルで試す

コマンドはdark-factoryリポジトリのルートから実行します。
Factory CLIにはPython 3.11以降とGitが必要です。

最初に読み取り専用の `workflow` を実行します。
工程順と各段階の進行条件を表示し、対象リポジトリ、実行状態、エージェント、GitHub、Dockerにはアクセスしません。

```sh
python3 plugins/factory/bin/factory workflow
```

モデルを使う実行では工程データを送るため、利用者の明示的な同意が必要です。
次の例はIssueを読み、要件段階まで実行します。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

GitHub連携は指定したIssueと明示的に選んだコメントだけを読み取ります。
GitHubへのプルリクエスト作成、Issueの更新、外部レビュー環境への配備は行いません。
実際のIssueを読むには認証済み `gh` が必要です。
オフラインではローカルのサンプルデータを使えます。

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
```

### 状態表示と次の対応

`status` は実行状態を表示し、再開操作は行いません。
`status.acceptance_mapping` に要求とテストの対応、計画の状態、識別値が表示されます。
`plan_status` が `bound` の場合、仕様と検証で同じ計画を使います。
`plan_sha256` は要求、受け入れ基準、テストIDから作る計画の識別値です。

| 対応状態 | 意味と対応 |
| --- | --- |
| `approved` | 対応表は承認済みです |
| `proposed` | 仕様がBLOCKされた際の未承認案で、指摘を解消して仕様を再評価します |
| `unevaluated` | 対応表は未評価です |
| `unavailable` | 保存済みの理由を確認し、`stop_gate.next_action` がある場合だけその操作を行います |

状態に `stop_gate` が含まれる場合、`reason` に停止理由が表示されます。
`next_action` は記録されている場合だけ実行してください。
状態表示だけで実行を再開したり、承認したりすることはありません。

## プラグイン

どちらか一方を選び、このチェックアウトまたは展開済みパッケージをマーケットプレイスとして登録します。

### Codex

```sh
codex plugin marketplace add /path/to/dark-factory
codex plugin add factory@dark-factory
```

### Claude Code

```sh
claude plugin marketplace add /path/to/dark-factory --scope user
claude plugin install factory@dark-factory --scope user --yes
```

## 実行環境

| 操作 | 必要な環境 |
| --- | --- |
| モデルを使う工程 | 両プラグインともCodex CLI 0.162.1を使用 |
| GitHub Issueの読み取り | 認証済み `gh`。読み取り専用 |
| プレビュー、検証、ローカル表示 | ローカルDocker Engineとレシピで指定した既存イメージ |
| 形式検査 | Lean 4.31.0 |
| Claude Codeプラグインの導入または起動確認 | Claude Code CLI |

Factoryはモデルに要求を送る前に禁止された機能が無効であることを確認します。
`--allow-model-data` は利用者の明示的な同意を得てから指定します。
Factoryは応答に含まれるモデル名と推論の強さだけを記録します。

運用者が検証手順を定めたレシピは対象アプリケーションのリポジトリ外に置き、プレビュー、検証、ローカル表示で共通して使います。
Docker上のプレビューはネットワークを無効にし、読み取り専用の複製を一般ユーザー権限で実行します。
Factoryはイメージを取得せず、リモートDockerにも接続しません。

## ガイド

| 計画と受付 | 運用と受け渡し | 検証と配布 |
| --- | --- | --- |
| [ソースグラフと編集](docs/source-tools.md) | [運用コマンド](docs/operator-tools.md) | [評価用コーパス](docs/evaluation.md) |
| [Issue受付](docs/issue-intake.md) | [実行環境の制御](docs/runtime-controls.md) | [Issue別の実装対応](docs/issue-coverage.md) |
| [要件確認と再開](docs/clarification.md) | [自己ホスト運用](docs/self-hosting.md) | [検証範囲](docs/verification.md) |
| [業務ルール](docs/business-rules.md) | [自己ホスト移行](docs/self-host-migration.md) | [Leanモデルの境界](docs/lean.md) |
| [根拠情報の事前取得](docs/evidence-learning.md) | [受け渡し記録](docs/delivery.md) | [配布物の作成](docs/packaging.md) |
| [変更リスクの追加条件](docs/change-risk.md) | [ローカルCIの契約](docs/local-ci-contract.md) | [版管理](docs/release-versioning.md) |
