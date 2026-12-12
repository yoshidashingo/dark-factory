# 検証記録

この文書では、0.14.1の検証対象コード、0.14.0配布物の範囲制限、変更前baseline、以前の0.1.0・0.12.0検証を分けます。Issueごとの現行ファイル、参照test ID、制限は[Issue別の実装・検査対応](issue-coverage.md)を参照してください。ファイル名やtest IDが載っていることだけでは、test実行・PASS・Issue closeを示しません。

## 0.14.1リリース後検証（2026-12-13 JST）

対象コードcommitは`c376f5867af012070c41e6a15d939bb9297d0a22`、treeは`6f72d27fee6bdc0cf628970bba59f7f377306a7c`です。この記録は検証対象commitの後に別のdocumentation-only変更として追加し、コードの検証対象と記録自身のrevisionを分けています。

### テスト

| Python | 結果 |
|---|---|
| 3.11.14 | 440件PASS、skip 0件 |
| 3.12.12 | 440件PASS、skip 0件 |
| 3.13.14 | 440件PASS、skip 0件 |
| 3.14.6 | 440件PASS、skip 0件 |

全環境でDocker統合とLean/Lake検査を有効にし、同じtest commandに`-B -W error::ResourceWarning`を指定しました。前後のmanifestは129ファイルで一致しました。

以下を各環境のPython実行ファイルで実行しました。`LEAN_4_31_0`はLean 4.31.0の固定絶対パスです。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory FACTORY_TEST_DOCKER=1 \
FACTORY_LEAN="$LEAN_4_31_0" \
python -B -W error::ResourceWarning -m unittest discover -s tests
```

### 配布ZIPと隔離CLI smoke

各targetを別出力先へ2回生成し、両回のZIPとprovenance sidecarがtargetごとに一致しました。各ZIPにはREADMEから参照される18件のguideと、`formal/lakefile.toml`が宣言する8件すべてのLean root（`OrderModel`、`OrderInvariant`、`RecipeApproval`、`ReviewVerdicts`、`SelfHostPolicy`、`StageGate`、`BusinessRules`、`ChangeRisk`）が含まれます。

| Target | ZIP members | SHA-256 | 隔離CLI smoke |
|---|---:|---|---|
| Codex | 63 | `fba8b4632ebfcce3574701062916da9874b767d201bed70f98f81c625a2c87ce` | Codex CLI 0.162.1、29 plugin files |
| Claude Code | 64 | `bf0d578da19b760bc2681626af738d18d452a8c4a8038f19445f1de6d54e5ff4` | Claude Code 2.1.346、30 plugin files |

両smokeはnetwork accessを拒否したsandbox内のtemporary homeで実行しました。各CLIでplugin enabled、6 skills、`factory --help`のexit 0を確認し、インストール済みpluginの全file bytesとmodeがZIPと一致しました。`factory self-host identity`はisolated Python 3.14.6で成功しました。これらは隔離CLI検査の記録であり、ユーザー領域のinstallやsync結果を示しません。

再現commandは次の形です。ZIP名とSHA-256は上記source commitにだけ適用されます。

```sh
CODE_SHA=c376f5867af012070c41e6a15d939bb9297d0a22
mkdir -p dist/repro-a dist/repro-b
for target in codex claude-code; do
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" --output "dist/repro-a/factory-0.14.1-$target.zip"
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" --output "dist/repro-b/factory-0.14.1-$target.zip"
  cmp "dist/repro-a/factory-0.14.1-$target.zip" \
    "dist/repro-b/factory-0.14.1-$target.zip"
  cmp "dist/repro-a/factory-0.14.1-$target.zip.provenance.json" \
    "dist/repro-b/factory-0.14.1-$target.zip.provenance.json"
done
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.14.1-codex.zip \
  --target codex --source-commit "$CODE_SHA"
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.14.1-claude-code.zip \
  --target claude-code --source-commit "$CODE_SHA"
```

## 0.14.0検証の再確認（2026-12-13 JST）

対象はcommit `aafa26b902f2dd93123e3e6b62ed2f17ebfb4b84`、tree `c4be7c91b4f1b0eb36a412f851348dfea1b9b4f1`です。この節は0.14.0当時の履歴であり、0.14.1の検証結果は直前の節に記録しています。

### テスト

| Python | 結果 |
|---|---|
| 3.11.14 | 413件PASS、skip 0件 |
| 3.12.12 | 413件PASS、skip 0件 |
| 3.13.14 | 413件PASS、skip 0件 |
| 3.14.6 | 413件PASS、skip 0件、`ResourceWarning`なし |

4環境でDocker統合とLean/Lake 4.31.0を有効にして実行しました。Python 3.14では`ResourceWarning`をerrorにしました。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory FACTORY_TEST_DOCKER=1 \
FACTORY_LEAN="<Lean 4.31.0の絶対パス>" \
<Python 3.11.14 / 3.12.12 / 3.13.14 / 3.14.6> \
  -B -W error::ResourceWarning -m unittest discover -s tests
```

### 配布ZIPとCLI smoke

同じcommitからtargetごとに別ディレクトリへ2回生成し、同じtargetのZIP bytesが一致しました。

| Target | ZIP members | SHA-256 | native CLI smoke |
|---|---:|---|---|
| Codex | 47 | `79ad70bd9d6873ee0a1c69a634f0aa9dd90f7767d48d871bd57f8b15c276d2fb` | Codex CLI 0.162.1、isolated install PASS |
| Claude Code | 48 | `12ff8bc647b28b3aa67aefc20340d18497b10af785e8d37c1487197a8f5d4c6f` | Claude Code 2.1.346、isolated install PASS |

各smokeは通信を拒否するsandboxで、target ZIPと同じsource commitを指定して実行しました。temporary homeへの導入後、Codexは29ファイル、Claude Codeは30ファイルについてZIPとのbytes・mode一致、plugin enabled、6 skillsの表示、`factory --help`のexit 0を確認しました。両方で`factory self-host identity`も通り、Python 3.9.6から隔離Python 3.14.6へのfallbackとrunner SHA-256 `75e855e95dca30cfaf9994ce3b5b8417dcf4f8440e2d22129a1be18041f6a37b`を確認しました。

smokeとは別の既存Codex登録では、0.14.0 pluginのsourceとcacheにある30ファイルすべてのbytes・modeが対象Git commitと一致し、plugin enabled、6 skillsをapp-server `skills/list`で確認しました。このsource installの結果をZIP smokeの29-file結果と混同しません。

再現するbuildとsmoke commandは次の形です。ZIP名とSHA-256は上記commitにだけ対応します。

```sh
CODE_SHA=aafa26b902f2dd93123e3e6b62ed2f17ebfb4b84
mkdir -p dist/repro-a dist/repro-b
for target in codex claude-code; do
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" --output "dist/repro-a/factory-0.14.0-$target.zip"
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" --output "dist/repro-b/factory-0.14.0-$target.zip"
  cmp "dist/repro-a/factory-0.14.0-$target.zip" \
    "dist/repro-b/factory-0.14.0-$target.zip"
  cmp "dist/repro-a/factory-0.14.0-$target.zip.provenance.json" \
    "dist/repro-b/factory-0.14.0-$target.zip.provenance.json"
done
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.14.0-codex.zip \
  --target codex --source-commit "$CODE_SHA"
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.14.0-claude-code.zip \
  --target claude-code --source-commit "$CODE_SHA"
```

### 配布物の範囲制限

当時のhash・provenance・native install結果は各ZIP内のmemberについての整合性を示しますが、READMEの全リンクやLakeの全rootを網羅したことは示しません。対象ZIPをREADMEと`formal/lakefile.toml`に照合すると、両targetで次のリンク先が欠けていました: `docs/evaluation.md`、`docs/issue-coverage.md`、`docs/issue-intake.md`、`docs/local-ci-contract.md`、`docs/operator-tools.md`、`docs/packaging.md`、`docs/release-versioning.md`、`docs/runtime-controls.md`、`docs/self-hosting.md`、`docs/self-host-migration.md`、`docs/source-tools.md`。Lake rootの`formal/RecipeApproval.lean`、`formal/ReviewVerdicts.lean`、`formal/SelfHostPolicy.lean`、`formal/StageGate.lean`と、`formal/self_host_policy_vectors.json`もZIPにありませんでした。したがって0.14.0のZIP smokeはmemberの整合性と導入を確認した範囲に限られ、完全な配布内容の合格根拠には使いません。

この欠落は0.14.1の配布ZIPで修正し、検査した結果を上の節に記録しました。0.14.0のtest・ZIP hash・CLI結果は、その当時の限定された検査範囲にのみ適用されます。

## 0.12.0 起動処理の最終検証（2026-12-12 JST）

対象はcommit `2086fe7b256ed5377dc6870a90af2f5c81dc8a85`（tree `45271b3b80b213e6e7f8d4766c6d73c294cebb65`）です。通常の直接コマンドは`status`を含めPython 3.11以上を選び、self-hostは隔離されていない起動を拒否します。後述の検証と同じDocker/LeanコマンドをPython 3.11.14、3.12.12、3.13.14、3.14.6で実行し、各環境348件すべてPASS、skip 0件でした。承認済みrecipeの5項目もすべてPASSしました。

## 0.12.0後続検証（2026-12-12 JST）

| 項目 | 結果 |
|---|---|
| 対象コードcommit | `e9fcc1b427369460b90c0e38992a0c41c156d91b` |
| 対象tree | `a043283b01235ac5cd1867f681deff84b09c00ea` |
| Python | 3.11.14、3.12.12、3.13.14、3.14.6の各環境で347件すべてPASS、skip 0件 |
| Docker/Lean | Docker統合検査とLean/Lake 4.31.0を含む。仕様変異9件をすべて拒否 |
| recipe検査 | 同じ独立review済み・通信なし・read-onlyのrecipeで5項目すべてPASS |

各Python環境で次のDocker/Lean検査を実行しました。`LEAN_4_31_0`はLean 4.31.0の固定実行ファイルを指します。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory FACTORY_TEST_DOCKER=1 \
FACTORY_LEAN="$LEAN_4_31_0" \
python -W error::ResourceWarning -m unittest discover -s tests
```

recipeのSHA-256は`a163a8f0a314c514e5c2338c343441fbb4321f5cfaa08e59758568affb59ed38`です。#75では、0.11時代のmixed grantを含む履歴を読み取り専用で参照できるようにしつつ、現行runtimeはmixed grantを引き続き拒否します。保存済みの3 runについて各8段階のstatus viewをローカルで読み取り、状態変更はしていません。実際のrun IDはこの記録に含めません。

下の0.12.0先行統合snapshotに記録したZIP SHA-256とidentity fingerprintは、commit `836a81ecb7ab8c2f16ceeb2d327792fc2142db2c`だけに適用されます。今回のcommitのpackage証拠はDraft PRに記録します。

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

## 0.12.0先行統合snapshot（2026-12-12 JST）

### 検証対象とテスト

| 項目 | 結果 |
|---|---|
| 対象コードcommit | `836a81ecb7ab8c2f16ceeb2d327792fc2142db2c` |
| 対象tree | `19393913a22c0920abc7c501e2a36829eddd4341` |
| Python | 3.11.14、3.12.12、3.13.14、3.14.6の各環境で346件すべてPASS、skip 0件 |
| Docker | Docker Desktop Engine 29.10.1で統合テストを実行 |
| Lean | Lean/Lake 4.31.0で検査。仕様を変異させた9件をすべて拒否 |
| recipe検査 | 独立review済み、通信なし・read-onlyのrecipeで5項目すべてPASS |

各Python環境で次のコマンドを実行しました。`LEAN_4_31_0`はLean 4.31.0の固定実行ファイルを指します。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory FACTORY_TEST_DOCKER=1 \
FACTORY_LEAN="$LEAN_4_31_0" \
python -W error::ResourceWarning -m unittest discover -s tests
```

recipeはSHA-256 `a163a8f0a314c514e5c2338c343441fbb4321f5cfaa08e59758568affb59ed38`です。5項目は構文、信頼境界と許可範囲、Issue/grantのdigest、BLOCK後の再試行、preview認証と隔離runner identityを確認しました。

### パス、Issue対応、配布物

- 検証対象treeの追跡ファイル113件についてWindows互換の名前検査と文書link検査がPASSしました。[Issue別の実装・検査対応](issue-coverage.md)は76件を掲載し、158件のtest参照を現行ファイルと照合しました。これはWindows実機での動作確認やIssueの完了を意味しません。
- 対象コードcommitからCodex/Claude Code向けZIPをそれぞれ2回生成し、各2つのZIPが同一であることと、detached provenanceを確認しました。
- 使用したCLIはCodex CLI 0.162.1とClaude Code 2.1.346です。対象コードcommitから作成したtarget ZIPのSHA-256は、Codex `22f36bdfb0fd90ad3ba2ed14c7a2701170b6dfa2588bd4e923b103f19d7b3203`、Claude Code `c9c5981c25c98210915a17b30606a827492dc041a691f0c9cbd008213a7c8b7c`です。通信を遮断した空の一時homeに各CLIのnative plugin機構で導入し、6 skills、0.12.0の有効化、`--help`、隔離実行時のidentityを確認しました。Codexの25ファイル、Claude Codeの26ファイルは、それぞれ配布ZIPと内容・modeが一致しました。
- 両CLIで一致したidentity SHA-256は`e7e9d137852357ef1c809145a82be7dd49d263f386ba249e37c4bc081cf1ffe4`です。Python 3.14.6の隔離実行（site無効、bytecode生成なし）で確認しました。

再現用のbuildとnative install smokeは次の形で実行しました。対象コードcommitをHEADとするclean checkoutで出力先を分けて2回生成し、各targetのZIPを比較した後、通信を拒否するmacOS sandbox内でsmokeを実行します。上記ZIPのSHA-256は対象コードcommit `836a81ecb7ab8c2f16ceeb2d327792fc2142db2c`だけに対応し、文書変更を含む後続commitには適用されません。

```sh
CODE_SHA=836a81ecb7ab8c2f16ceeb2d327792fc2142db2c
mkdir -p dist/repro-a dist/repro-b
for target in codex claude-code; do
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" \
    --output "dist/repro-a/factory-0.12.0-$target.zip"
  python3.14 scripts/package_factory.py --target "$target" \
    --source-commit "$CODE_SHA" \
    --output "dist/repro-b/factory-0.12.0-$target.zip"
  cmp "dist/repro-a/factory-0.12.0-$target.zip" \
    "dist/repro-b/factory-0.12.0-$target.zip"
done
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.12.0-codex.zip \
  --target codex --source-commit "$CODE_SHA"
sandbox-exec -p '(version 1)(allow default)(deny network*)' \
  python3.14 scripts/factory_package_smoke.py \
  --zip dist/repro-b/factory-0.12.0-claude-code.zip \
  --target claude-code --source-commit "$CODE_SHA"
```

### 実行範囲

計画にはgpt-6.2-sol / xhigh、実装・検証・reviewにはgpt-6-luna / maxが指定されていました。providerが解決したmodel名とeffortはAPI応答に含まれず、実設定は未確認です。今回、新たな実model呼び出しや外部deploymentは行っていません。

この記録は上記のtested SHAとtreeに対する結果です。文書のみの変更を含む後続commitのSHAや配布ZIPを検証済みとは扱いません。Issue別の対応表は実装とtest参照の索引であり、Issue完了、default branchへのmerge、公開済み配布物を意味しません。再現手順は[packaging](packaging.md)と[release versioning](release-versioning.md)を参照してください。
