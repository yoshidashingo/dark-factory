# 検証記録

この文書では、変更前baseline、以前の0.1.0検証、0.12.0候補の最終検証を分けます。Issueごとの現行ファイル、参照test ID、制限は[Issue別の実装・検査対応](issue-coverage.md)を参照してください。ファイル名やtest IDが載っていることだけでは、test実行・PASS・Issue closeを示しません。

## 変更前baseline: 2026-12-12

| 項目 | 結果 |
|---|---|
| 対象commit | d659f76b4be7949526534d1284e3c95d2bb5af8e |
| Python | 3.14.6 |
| unit/integration | 203件PASS |
| Docker | Docker統合検査を含む |
| Lean | Lean 4.31.0を含む |

この結果はopen issue統合前のbaselineです。0.12.0候補、追加変更、現在のCodex/Claude package導入を検証した結果ではありません。203件というbaselineの数を、後続commitのtest countとして転用しません。

再現用のローカルentry pointは[scripts/factory_verify.py](../scripts/factory_verify.py)です。Python matrix、Lean、Dockerの実行とskip理由は[ローカル検証契約](local-ci-contract.md)に記載しています。Dockerは既定でskipされ、--dockerを明示した場合だけ実行します。Python/Lean不足やskipをPASSには数えません。

## 以前の0.1.0検証: 2026-12-09

以下はcommit 73e884d2d6212c1fbeee5bf941290db095dd2c5aでの記録です。同commitのplugin manifestは0.1.0です。詳細は折りたたみ内に原記録の内容を保持します。76件のtest結果、F01–F12、review記録はこの版のみに適用され、0.12.0候補の証拠ではありません。

<details>
<summary>0.1.0の過去の検証記録（2026-12-09、73e884d2d6212c1fbeee5bf941290db095dd2c5a）</summary>

### 実行記録と設定

- unit、source、workflow、branch、Docker preview、Lean検査はPython 3.11と3.14で実行し、各環境76 tests、skipなし、すべてPASS。Python 3.14ではResourceWarningをerror扱いにし、warningはありませんでした。
- Codex CLI 0.162.1を使用。GPT-6 Lunaのmodel pilotではlocal synthetic issue #42を使い、GitHubにはアクセスしていません。
- 指定した設定は、計画がgpt-6.2-sol / xhigh、実装者とreviewerがgpt-6-luna / maxでした。providerが解決したmodelやeffortは実行履歴に記録されていません。指定値と実際の設定が一致したとは確認していません。
- model pilotは8段階を完了。2回のBLOCK後、修正・再試行して全段階がPASSしました。生成branchはbase 911bc0a、commit be8d748で、index.htmlの1行を変更。元checkoutのbranch、index、作業ツリーは不変でした。
- previewはoperator指定のローカルimageとreview済みsnapshotを使用。static、acceptance、red_teamを含む4 checksがPASSしました。loopbackの実HTTP GETでREADY FOR REVIEWを受信し、serveはstoppedを返し、Docker containerは残りませんでした。
- GitHub接続はmodel pilotと分け、cli/cli#14055の正確なpublic issue URLをread-only取得。run stateにgithub_read_only provenance、URL、CLOSED stateを保存。GitHubへの書き込みはありません。
- ZIPを独立した一時marketplace directoryに展開し、空の一時CODEX_HOMEを使うCodex CLI 0.162.1に導入。marketplace登録、plugin 0.1.0のinstalled/enabled状態、6 skillsの表示、導入済みlauncherによるfixture status参照を確認。
- 別checkoutに同名のambient factory packageがある状態で、Codex launcherのno-issue startを確認。analyzeとgraphのreviewがPASSし、completed_through: graph、paused_at: requirements。runにissueもreview branchもありませんでした。同じlauncherのgraph query READMEはpinned Git SHA上のREADME.md line 3からindex.htmlへのedge evidenceを返しました。

### 機能別の結果

| ID | 当時の状態 | 根拠と範囲 |
|---|---|---|
| F01 | PASS | ZIPを一時marketplace directoryに展開し、空のCODEX_HOMEへ実CLIで導入。0.1.0のinstalled/enabled状態、6 skills、fixture status参照を確認。 |
| F02 | PASS | CLIの14 testsと別checkoutのlauncherで確認。issueなしstartはanalyze/graphまで進みrequirementsで停止。through analyze、through graph、無効入力を確認。 |
| F03 | PASS | branch be8d748はbase 911bc0aから派生。変更はindex.htmlの1行で、元checkoutは不変。branch/artifact整合性とworktree保護も検査。 |
| F04 | PASS | cli/cli#14055を正確なGitHub URLでread-only取得。provenanceとstateを確認し、作成・更新・コメント・closeは実施せず。 |
| F05 | PASS | statusのstage、試行、停止gate、review結果、関連commitを安全な項目に限定するCLI/workflow検査。 |
| F06 | PASS | runの固定revision、commit済みfile node、Python importとMarkdown相対linkのedge evidenceを検査。実launcherでREADME.md line 3からindex.htmlへのedgeを確認。 |
| F07 | PASS | 各stageの独立review gate、必須check、BLOCK後の停止、修正後の再試行を検査。model pilotでも2回のBLOCK後にPASS。 |
| F08 | PASS | workerと独立reviewerの役割・証跡を分け、review不在・拒否時に後続段階へ進まないことを検査。実際のmodel設定は観測していません。 |
| F09 | PASS | Docker previewのread-only snapshot、networkなし、image ID/snapshot digest、healthを検査。4 checksとHTTP GETが成功し、serve停止後にcontainerなし。外部deployは未実施。 |
| F10 | PASS | Python 3.11/3.14で各76 tests、skipなし。Docker統合とLean 4.31.0を有効にした記録。Python 3.14のResourceWarningなし。 |
| F11 | PASS | Lean 4.31.0のscoped theorem、正常モデル、mutantでのproof failure、対応するPython runtime propertyを確認。[Lean検証pilot](lean.md)に範囲を記載。 |
| F12 | PASS | 実Codex CLIでsynthetic issue #42の8段階pilotを完了。2回のBLOCK後のretry、loopback preview GET、cleanup、元checkout不変を確認。public Issueのread-only確認は別記録。 |

### Phase reviewでの修正

| Phase | reviewで見つかった点 | 当時の結果 |
|---|---|---|
| 0 | 計画の対象範囲と受け入れgate | PASS |
| 1 | replace ref処理の境界 | 修正後に再review PASS |
| 2 | blob preflight、Docker trust、診断log | 修正後に再review PASS |
| 3 | predecessor context、recipe、image pinning | 修正後に再review PASS |

### 当時の未検証範囲

GitHub連携は指定Issueのread-only取得のみで、GitHub書き込みや他サービスとのticket/CI/CD統合は未実施。previewはlocal Dockerに限定し、Windows実機でのcheckout・実行は未確認です。commit済みpathの互換性検査はWindows実機testの代替ではありません。

</details>

## 0.12.0候補の最終検証

- package versionは0.12.0です。対象にはCodex/Claude Code用manifests、marketplace、target別ZIP/provenance、Codex CLIの事前確認を含みます。
- Codex CLI 0.162.1の版・禁止機能の事前確認は[operator tools](operator-tools.md)にあります。この確認はmodelを呼び出していません。providerが返すmodel名・effortの実測値は含みません。
- 現在の記録には、open issue統合後の最終test count、skip内訳、Docker/Lean/Python環境、Codex/Claude package smokeの結果がありません。最終検証のtarget SHAは未記録です。
- repository方針が指定するmodel/effortは、計画がgpt-6.2-sol / xhigh、実装・検証・reviewがgpt-6-luna / maxです。実際にproviderが解決した値は履歴に出ていないため、内部設定まで確認したとは記載しません。
- 最終記録は実行したcommit SHA、環境、pass/fail/skip数、Docker/Leanの有効状態、package targetごとのsmoke結果を確認してから別の証拠commitで追加します。証拠commit自身が参照するtested SHAには、その前に実測したcommitだけを使います。
- issue coverageは実装/検査対応の索引であり、Issue完了、default branchへのmerge、公開済み配布物を意味しません。再現可能な手順は[packaging](packaging.md)と[release versioning](release-versioning.md)にあります。
