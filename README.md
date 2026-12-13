# dark-factory

dark-factoryは、固定したGitコミットを入力に、要件整理、仕様作成、実装、独立レビュー、ローカル検証を進めるソフトウェア開発基盤です。ソース内の配布版は **0.14.7** です。同じFactory runtimeから、CodexとClaude Code向けのプラグイン配布物を作成できます。

外部サービスへのpull request作成やレビュー環境へのdeployは行いません。GitHub連携は指定Issueなどの読み取りに限り、IssueやPRの作成・更新・コメント・closeは行いません。配布用ZIPの作成、検証、tag付け、公開はそれぞれ別の操作です。

## 主な機能

Factoryには `analyze`、`graph`、`requirements`、`spec`、`implement`、`preview`、`verify`、`report` の8段階があります。各段階は固定した先行成果物、workerのartifact、独立review、決定的checkを検査します。実行前の構成は読み取り専用の `factory workflow` でJSON表示できます。

- **レビュー拒否後の再試行:** 1段階の試行上限は、再開をまたいで合計3回です。直前のStore呼び出しでモデルのタイムアウトを記録した場合に限り、自動で再試行します。次の試行を始める前に、保存済みの試行番号、失敗理由、残り回数をロック内で照合します。別の実行が先に進んでいた場合は、追加の試行回数を使わずに停止します。#72では、analyzeの独立レビューが不足資料を示す有効なIDを返した場合だけ、固定commitの追加資料を使って新しいレビューを1回実行します。#76では、以前BLOCKされた成果物と同じ安定digestを再レビューしてPASSにできません。変更成果物の再試行には固定reason codeが必要で、試行予算はリセットされません。
- **graphレビューの矛盾した応答:** 独立reviewerが `PASS` / `none` と登録済み指摘IDを同時に返した場合、その応答を合格として使わず、同じ固定graph・根拠・registryを渡して新しいreviewerに指摘ごとの処置と根拠を確認します。全IDの処置が `cleared` で、個別根拠があり、決定的checkも通った場合だけPASSです。`confirmed` / `unresolved` と新しい指摘はBLOCKに残します。IDの混在・重複・不明、欠落・空欄・矛盾する再確認はfail closedで記録し、必要な次の明示的 `stage` 呼び出しで保留中IDだけを再確認します。承認gateは追加しません。
- **段階的な変更リスクgate:** pinned baseと候補の両方から影響pathを調べ、`low`〜`unknown`を判定します。`high`と`unknown`は独立review 2件とrollback承認を要し、未解決のcoverage欠落は承認で免除できません。すべての非`low`変更はacceptance check mappingを要します。[変更リスク運用](docs/change-risk.md)を参照してください。
- **要件の確認:** 重要な曖昧さや矛盾があれば一度に1問を保存して同じrunを止め、根拠・推奨案付きの選択肢を運用者に示します。軽微な曖昧さは仮定として残します。[質問への回答方法](docs/clarification.md)を参照してください。
- **固定ソースの調査:** Git commitからソースグラフを作り、Python import・定義・参照、Markdown相対link、限定したWiki linkを根拠付きで記録します。検索/export、行範囲・symbol取得、reverse dependency impact、型付き範囲編集、任意のparser cache、systemごとの承認済みfacts/rulesを使えます。これらは選択したcommitから読み、dirty worktreeの本文を証拠として使いません。
- **型付き業務ルール:** 運用者がreviewed fact/rule、exact GitHub Issue、依存path、minor-unit predicate、recipe内acceptance checkを明示承認すると、固定caseをpreview内で実行してhost側の期待結果と状態を照合します。境界caseに加え、拒否時に既存ledgerが保たれることも確認します。実アプリ向けのbindingは自動作成・有効化されません。[運用手順](docs/business-rules.md)にCLI、境界値、recipe observer形式、freshnessと再承認条件があります。
- **review evidence prefetchの提案:** 有効なanalyze retry evidenceからprivate policyを提案し、別operatorがdigestを確認して承認した場合だけ通常runで使えます。prefetch policyはdefault offで、scoped self-host runには適用しません。実アプリ向けpolicyは有効化していません。[説明](docs/evidence-learning.md)を参照してください。
- **Issue受付:** 指定Issueや明示選択したcommentを読み、長い本文の範囲選択、独立した採否レビュー、依存順の診断、ローカルqueue、branch更新の再評価を行えます。Issue本文とcommentは未信頼データとして扱います。
- **recipeに基づくpreview:** 運用者のrecipeは対象repositoryの外に置きます。Docker previewはローカルのimmutable imageを使い、networkなし、read-only snapshot、非rootで実行します。verify/serveでは同じrecipeとkeyed preview authorizationを再確認します。serveはloopbackだけで公開し、TTLまたは終了操作で片付けます。
- **自己改修のscope:** self-host runner、Issue、base、recipe、image、許可pathをdigestで結びます。executionとverificationのgrantを分け、既知の制御pathと未知pathを拒否します。
- **ローカル受け渡し記録:** 検証receipt、offline Draft PR plan、local fake provider lifecycleを記録できます。これらは外部へのPR作成やprovider deployではありません。

モデルへstage dataを送る `start`、`stage`、再開用の `issue --through` では `--allow-model-data` が必要です。Codex実行時は、確認済みの対応版と禁止機能の無効化を入力前に調べます。現在のローカル確認対象はCodex CLI `0.162.1` です。providerが返さないmodel名やeffortは観測済みとは記録しません。

## 必要な環境

- Python 3.11以降とGit。
- model実行には、確認済みのCodex CLI `0.162.1` と必要なruntime controls。
- live GitHub Issueを読む場合は、認証済み `gh`。オフラインではIssue fixtureも使えます。
- preview/verify/serveにはローカルDocker Engineと、recipeで指定した既存imageが必要です。imageのpullやremote Docker接続は行いません。
- Lean 4.31.0は形式検証に使います。実行契約は[docs/local-ci-contract.md](docs/local-ci-contract.md)、形式モデルの境界は[docs/lean.md](docs/lean.md)を参照してください。
- Claude Code CLIはClaude Code向けpluginを導入・smoke確認する場合に必要です。

## プラグインの導入

Codex向けのsource checkoutまたは展開済みZIPをmarketplaceとして登録します。

```sh
codex plugin marketplace add /path/to/dark-factory
codex plugin add factory@dark-factory
```

Claude Code向けはnative marketplaceとplugin manifestを使います。

```sh
claude plugin marketplace add /path/to/dark-factory --scope user
claude plugin install factory@dark-factory --scope user --yes
```

両方のプラグインは `factory:start`、`factory:stage`、`factory:issue`、`factory:status`、`factory:graph`、`factory:serve` の6 skillsを含みます。導入確認では対象CLI用の隔離設定を使い、通常のユーザー設定を変更しません。

## CLIの使い方

source checkout内のCLIを直接使う場合:

```sh
python3 plugins/factory/bin/factory --help
```

固定stage順、各段階の先行依存とgateは読み取り専用JSONで確認できます。このcommandはrepository、run state、agent、GitHub、Dockerにアクセスしません。

```sh
python3 plugins/factory/bin/factory workflow
```

Issueなしで開始すると、固定commitのanalyzeとgraphを実行し、requirementsの前で停止します。モデルへデータを送るため、明示的な同意が必要です。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --allow-model-data
```

Issueだけをrunへbindする操作は、GitHubからIssueを読み、ローカルstateを更新します。次の例は `--through` がないのでmodelを呼びません。

```sh
python3 plugins/factory/bin/factory issue \
  --repo /path/to/application \
  --run RUN_ID \
  --issue "owner/repository#123"
```

Issue、運用者のrecipe、model-data consentを指定して実行する例です。長いIssue本文や選択commentの範囲指定、triageのHOLD releaseは[docs/issue-intake.md](docs/issue-intake.md)を参照してください。

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --recipe /absolute/path/to/preview-recipe.json \
  --allow-model-data
```

`stage` は1段階を実行します。verifyには承認済みpreviewと同じrecipeを再指定します。BLOCK後に修正artifactを明示的に再試行するときは固定reason codeを渡します。

```sh
python3 plugins/factory/bin/factory stage verify \
  --repo /path/to/application --run RUN_ID \
  --recipe /absolute/path/to/preview-recipe.json \
  --allow-model-data

python3 plugins/factory/bin/factory stage requirements \
  --repo /path/to/application --run RUN_ID \
  --retry-reason independent_evidence_added \
  --allow-model-data
```

`status` はrunの安全な投影を表示し、`graph query/export` は承認済みpinned graphを扱います。recipe, issue, events, timeout, deliveryのその他のCLI例は各ガイドを参照してください。

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory graph query "payment" --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory graph export --repo /path/to/application --run RUN_ID
python3 plugins/factory/bin/factory serve --repo /path/to/application --run RUN_ID \
  --recipe /absolute/path/to/preview-recipe.json --ttl-seconds 3600
```

仕様の後は`status` JSONの`status.acceptance_mapping`で要求から受入checkまでの対応を確認します。`plan_sha256`は要求・基準・check IDから作るplanのSHA-256で、`plan_status: bound`と合わせて読みます。

| `acceptance_mapping.status` | 読み方と次の対応 |
| --- | --- |
| `approved` | 対応が承認済み。`requirements`のREQ→AC→check IDと`plan_sha256`を照合します。 |
| `proposed` | BLOCKされた仕様の対応案です。`approval: not_approved`の間は受入条件として扱わず、指摘を解消して仕様を再評価します。 |
| `unevaluated` | 受入checkへの対応が未評価で、planは未確定です。check IDを設定して仕様を再評価します。 |
| `unavailable` | 対応を確認できません。固定の`reason`と`stop_gate.next_action`を読み、仕様根拠を整えるまで次段階へ進みません。 |

停止時は`stop_gate.reason`が理由、`stop_gate.next_action`が次の操作の案内です。承認が必要な操作は利用者の明示承認を確認します。`next_action`がない場合は操作を推測せず、保存された仕様とstatusを確認します。

### 業務ルールと evidence prefetch

業務ルールの登録には、review済みfact/ruleと運用者の明示承認が必要です。planの一覧には、fact originと依存pathをすべて`--allowed-path`で渡します。固定caseでは通常の境界値に加え、初期ledgerを持つ拒否caseを検査します。個別の登録、observer recipe、stale時の再承認手順は[業務ルール運用ガイド](docs/business-rules.md)を参照してください。

```sh
REPO=/path/to/application
REVISION="$(git -C "$REPO" rev-parse HEAD)"
PYTHONPATH=plugins/factory python3.11 -m factory.knowledge machine-rules list \
  --repo "$REPO" --revision "$REVISION" \
  --issue-url https://github.com/owner/repository/issues/123 \
  --issue-number 123 \
  --allowed-path policy.md \
  --allowed-path src/refunds.py \
  --allowed-path tests/test_refunds.py

PYTHONPATH=plugins/factory python3.11 -m factory.evidence_learning status
```

evidence prefetchの候補作成と別operatorによる承認は明示操作です。policyは初期状態で無効です。提案・承認・停止の条件は[evidence-learning guide](docs/evidence-learning.md)を参照してください。

### オペレーター用コマンド

```sh
python3 scripts/factory_doctor.py --json
python3 scripts/factory_recipe_check.py --repo /path/to/application --recipe /path/to/recipe.json
python3 scripts/factory_issue_triage.py dependencies --input /path/to/dependencies.json
python3 scripts/factory_run_index.py --repo /path/to/application
factory status --repo /path/to/application --run RUN_ID \
  | python3 scripts/factory_run_metrics.py
```

`factory_doctor.py` と `factory_recipe_check.py` はmodelやDockerを起動しません。運用条件と各commandの入出力は[docs/operator-tools.md](docs/operator-tools.md)と[docs/issue-intake.md](docs/issue-intake.md)を参照してください。

## 自己改修

self-host操作は対象repository外の信頼済みrunnerから起動してください。直接実行するlauncherはPythonの隔離flagを指定します。identityはrunner fingerprintと、秘密pathを出さないPython isolation情報を表示します。

```sh
python3 -I -S -B plugins/factory/bin/factory self-host identity
python3 -I -S -B plugins/factory/bin/factory self-host receipt \
  --repo /path/to/dark-factory --run RUN_ID \
  --self-host-grant /path/outside/repository/grant.json \
  --recipe /path/outside/repository/preview-recipe.json
```

Scoped runのgrantはcaller-owned regular JSON fileで、対象repositoryとGit common directoryの外に置きます。runner、issue、base、recipe、image、許可pathのdigestを照合します。execution pathと独立verification pathは同じgrantに含められません。詳細は[self-hosting guide](docs/self-hosting.md)と[self-host migration design](docs/self-host-migration.md)を参照してください。

## 0.14.7配布物の作成と検査

`0.14.7` はpackager、Codex/Claude Codeのplugin manifest、Claude Code marketplaceで一致させる配布版です。Codex marketplaceは専用のsourceとpolicy fieldsを使います。ZIPは完全なcommit IDから作成し、別ファイルのprovenance sidecarにcommit、target、ZIPとmemberのdigestを記録します。配布物の作成と導入検査はsource checkout向けのdeveloper commandです。

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
python3 scripts/package_factory.py --target codex \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.7-codex.zip
python3 scripts/package_factory.py --target claude-code \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.7-claude-code.zip

python3 scripts/factory_package_smoke.py \
  --zip dist/factory-0.14.7-codex.zip --target codex \
  --source-commit "$SOURCE_COMMIT"
python3 scripts/factory_package_smoke.py \
  --zip dist/factory-0.14.7-claude-code.zip --target claude-code \
  --source-commit "$SOURCE_COMMIT"
```

ZIPを作成してもtag付けや公開は行われません。再現可能な配布とrollbackは[docs/packaging.md](docs/packaging.md)と[docs/release-versioning.md](docs/release-versioning.md)に記録しています。

## ドキュメントと検証記録

- [変更リスクの判定、追加gate、regression mapping](docs/change-risk.md)
- [要件確認の質問、stdin回答、同一run再開](docs/clarification.md)
- [ソースgraph、knowledge、型付き編集](docs/source-tools.md)
- [Issue受付、triage、queue](docs/issue-intake.md)
- [recipe、doctor、timeout、retry、event](docs/operator-tools.md)
- [runtime controls、recipe binding、preview期間](docs/runtime-controls.md)
- [receipt、offline PR plan、provider contract](docs/delivery.md)
- [Local CIとPython/Lean/Dockerの実行契約](docs/local-ci-contract.md)
- [固定評価corpus](docs/evaluation.md)
- [型付き業務ルール運用](docs/business-rules.md)
- [Evidence prefetch learning](docs/evidence-learning.md)
- [self-host運用](docs/self-hosting.md) / [移行設計](docs/self-host-migration.md)
- [Issue別の実装・検査対応](docs/issue-coverage.md)
- [以前の検証と現行候補の検証範囲](docs/verification.md)
