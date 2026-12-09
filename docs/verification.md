# 受け入れ検証記録

記録時点: 2026-12-09のrelease recheck。受け入れ条件は[docs/acceptance.md](acceptance.md)のF01–F12に対応します。Phase 0–3では実装者と別のRed Team reviewerが各phaseを確認し、すべてPASSしました。指摘された事項は修正後に再レビューされています。追加したno-issue `start` の変更とCodex pluginの導入も、別checkoutから実確認しました。

## 実行と設定の記録

- unit、source、workflow、branch、Docker preview、Leanの検査はPython 3.11と3.14で実行し、両環境で76 tests、skipなし、すべてPASSでした。Python 3.14では`ResourceWarning`をerror扱いにし、warningはありませんでした。
- Codex CLI `0.162.1`を使いました。GPT-6 Lunaのmodel pilotにはlocal synthetic issue `#42`を使い、GitHubにはアクセスしていません。
- セッション作成に要求した設定は、計画が `gpt-6.2-sol` / `xhigh`、実装者とreviewerが `gpt-6-luna` / `max` です。実行履歴にproviderが解決したmodelやeffortの応答値は記録されていないため、要求設定とprovider実設定を同一とは確認していません。
- model pilotでは8段階を完了しました。途中で2回の`BLOCK`を記録し、修正と再試行の後に全段階がPASSしました。生成branchのbaseは`911bc0a`、commitは`be8d748`で、変更は`index.html`の1行です。元checkoutのbranch、index、作業ツリーは変更されませんでした。
- previewはoperatorが指定したローカルイメージと、レビュー済みsnapshotを使いました。recipeの4 checksは`static`、`acceptance`、`red_team`のカテゴリを含み、すべてPASSしました。loopbackの実HTTP GETで`READY FOR REVIEW`を受け取り、`serve`は`stopped`状態を返し、Docker containerは残りませんでした。
- GitHubの実接続確認はmodel pilotと分けて実施しました。`cli/cli#14055`の正確なpublic issue URLをread-onlyで取得し、run stateに`github_read_only` provenance、正確なURL、`CLOSED` stateを保存しました。GitHubへの書き込みはありません。
- ZIPは独立した一時marketplace directoryに展開し、空の一時`CODEX_HOME`を使うCodex CLI `0.162.1`へ導入しました。`codex plugin marketplace add <extracted> --json`は`dark-factory`を登録し、`codex plugin add factory@dark-factory --json`はv0.1.0を追加しました。`plugin list --json`ではinstalled/enabledを確認し、別のsynthetic checkoutからapp-server `skills/list`で6 skills (`factory:start`、`factory:stage`、`factory:issue`、`factory:status`、`factory:graph`、`factory:serve`)を確認しました。導入済みlauncherの`status`でfixture runを読めることも確認しました。
- Codex CLI launcherを、別checkoutに意図的に同名のambient `factory` packageがある状態で実行しました。no-issue `start` は`analyze`と`graph`を実行して両方のreviewがPASSし、`completed_through: graph`、`paused_at: requirements`を返しました。runにissueもreview branchもありませんでした。同じinstalled launcherの`graph query README`は、pinned Git SHA上の`README.md` line 3から`index.html`へのedge evidenceを返しました。

## 機能別の結果

| ID | 状態 | 根拠と制限 |
|---|---|---|
| F01 | PASS | ZIPを独立した一時marketplace directoryに展開し、空の一時`CODEX_HOME`に実CLIで導入。marketplace登録、v0.1.0のinstalled/enabled状態、別checkoutから見える6 skills、導入済みlauncherによるfixture status参照を確認。 |
| F02 | PASS | CLIの14 testsと、別checkout上のinstalled launcherで確認。issueなしの`start`は`analyze`と`graph`を作成・reviewし、`requirements`で停止。`--through analyze`はgraph前で停止し、`--through graph`はissueなしでgraphまで進む。無効入力もfail-closed。 |
| F03 | PASS | 実行branch `be8d748` はbase `911bc0a`から派生し、確認された変更は`index.html`の1行。元checkoutは不変。branchとartifactの整合性、作業ツリー保護の検査も通過。 |
| F04 | PASS | `cli/cli#14055`を正確なGitHub URLでread-only取得し、provenanceとstateを確認。作成・更新・コメント・closeは実行していない。synthetic issue `#42`の結果とは別の証跡。 |
| F05 | PASS | run statusのstage、試行、停止gate、レビュー結果と関連commitを安全な項目に限定するCLI・workflow検査が通過。 |
| F06 | PASS | graph queryの結果がrunの固定revisionに一致すること、commit済みfile nodesとPython import／Markdown相対linkから得たedge evidenceをsource・workflow検査で確認。実launcher queryでもpinned `README.md` line 3 → `index.html` edgeを確認。 |
| F07 | PASS | 各stageの独立review gate、必須check、BLOCK後の停止、修正後の再試行をテストで確認。model pilotでも2回のBLOCKとその後のPASSを記録。 |
| F08 | PASS | stage workerと独立reviewerの役割・証跡を分け、review不在・拒否時に後続段階へ進まない検査が通過。実行履歴のmodel設定は下記のとおり要求値のみ。 |
| F09 | PASS | Docker previewでread-only snapshot、networkなし、image IDとsnapshot digestの一致、healthを確認。4 checksがPASSし、実HTTP GET成功後にserveを停止。`docker ps`に残存containerなし。外部preview serviceへのdeployはしていない。 |
| F10 | PASS | Python 3.11と3.14の両環境で76 tests、skipなし。Docker統合確認とLean 4.31.0を有効にした結果。Python 3.14は`ResourceWarning`をerror扱いにしてもwarningなし。 |
| F11 | PASS | Lean 4.31.0のscoped theorem、正常モデルのproof、意味のあるmutantによるproof failure、対応するPython runtime propertyを確認。[Lean検証pilot](lean.md)に範囲と再現方法を記載。 |
| F12 | PASS | 実Codex CLIによるsynthetic issue `#42`の8段階model pilotが、2回のBLOCKとretry後に完了。local loopback previewのGET、cleanup、元checkout不変を確認。public GitHub issueのread-only確認は別途実施し、GitHub書き込みはゼロ。 |

## Phase reviewの修正記録

| Phase | 独立reviewで見つかった点 | 状態 |
|---|---|---|
| 0 | 計画の対象範囲と受け入れgate | PASS |
| 1 | replace ref処理の境界 | 指摘を修正し、再レビューPASS |
| 2 | blob preflight、Docker trust、診断log | 指摘を修正し、再レビューPASS |
| 3 | predecessor context、recipe、image pinning | 指摘を修正し、再レビューPASS |

## 未検証範囲

GitHub連携で実証したのは指定issueのread-only取得のみで、GitHubへの書き込みや他サービスとのticket/CI/CD統合は未実施です。previewはlocal Dockerに限定し、Windows実機上でのcheckout・実行は確認していません。コミット済みpathの互換性検査は実施しましたが、Windows実機テストの代替ではありません。
