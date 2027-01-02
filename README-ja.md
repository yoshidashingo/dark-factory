<h1 align="center">Factory</h1>

<p align="center">
GitHub Issueからローカルのレビュー用ブランチと検証レポートを作るAIソフトウェアファクトリーです。
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

<p align="center">
<a href="#依頼の始め方">依頼の始め方</a> •
<a href="#クイックスタート">クイックスタート</a> •
<a href="#空のプロジェクトから始める">空のプロジェクトから</a> •
<a href="#プロトタイプに導入する">プロトタイプに導入</a> •
<a href="#issueからレポートまで">使い方</a> •
<a href="#機能一覧">機能一覧</a> •
<a href="#runが止まったら">止まったら</a> •
<a href="#安全と承認">安全と承認</a> •
<a href="#ガイド">ガイド</a>
</p>

Factoryは、Issueをもとに要件、仕様、実装、検証を順に進めます。検査、独立したAIレビュー、人の承認のうち必要なものが揃わなければ、その工程で止まります。AIに変更案を作らせつつ、根拠を確かめてから採用したい場合に向いています。コマンドラインのほか、Claude Code、Codex、[OpenCode](#opencode)からも使えます。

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
- **しないこと**: マージとデプロイ。pushとPull Requestの作成は、指示したときだけ行います。合格後の `delivery pr-create` か、開始時の `start --create-pr` です（[公開の条件](docs/delivery.md#publish-a-passed-run-as-a-pull-request)、英語）。作ったあとは `delivery pr-status` で、CIとレビューの状態を読み取りだけで確かめます（[追跡](docs/delivery.md#follow-up-the-pull-request)、英語）。既存のPull Requestやブランチを起点にすることもできません（[依頼の始め方](docs/entry-points.md)）。
- **最後に判断するのは人です**: レビューや検査にも見落としはあります。期待どおりに動くかどうかは、現場の具体例を使って人が確認してください。

この文書でよく使う用語は3つです。**run**は、特定のコミットを対象に上の工程を進める1回分の実行です。**ゲート**は、次の工程へ進むために満たす必要がある条件です。**レシピ**は、アプリをDockerでプレビューし、テストする方法を利用者が書いたJSONファイルです。

なぜこの作りなのかは[大原則](docs/principles-ja.md)で、仕組みの図と工程ごとの条件は[仕組みと主な機能](docs/features-ja.md)で説明しています。

## 依頼の始め方

| やりたいこと | 始め方 |
| --- | --- |
| コードがない状態から新しく作る | [空のプロジェクトから始める](#空のプロジェクトから始める)の手順に進みます。 |
| 動く試作を作り直さずに、続きを開発する | [プロトタイプに導入する](#プロトタイプに導入する)の手順に進みます。 |
| Issueを決めずにアプリを調べる | `start`（`factory:start`）。分析とソースグラフの作成で止まります。 |
| GitHub Issueから変更を作る | `start --issue`。途中のrunには `issue`（`factory:issue`）でIssueを結び付けます。 |
| Issueを立てずに試す | `--issue owner/repo#番号` と一緒に、`--issue-fixture` で依頼内容のJSONを渡します。 |
| 大きな依頼を分ける | `factory:issue-refine` で小さなIssueの案に分けます。案をIssueにしてから、`queue` で順に処理します。 |

既存のPull Requestやブランチからの開始、JiraやBacklogの直接読み込みはできません（[依頼の始め方と、扱わない範囲](docs/entry-points.md)）。

## 始める前に

| やりたいこと | 必要なもの |
| --- | --- |
| 概要を見る | GitとPython 3.12か3.14（ほかの版はサポート対象外） |
| アプリを分析する | サインイン済みのモデルCLIを1つ。Codex CLI 0.162.1（既定）、またはClaude Code 2.1.351以降の2.x |
| GitHub Issueを読み込む | サインイン済みの `gh` と、`origin` がIssueと同じ `github.com` のリポジトリを指すアプリ |
| Pull Requestを作成する | `origin` のリポジトリへのpushとPull Requestの作成ができる、サインイン済みの `gh` |
| プレビュー、検証、ローカル表示 | ローカルのDocker Engine、レシピ、レシピで指定した取得済みのイメージ |

対象のアプリは、コミットが1つ以上あるGitリポジトリに置いてください。名前か内容が認証情報の検査に当たるファイルがコミットされていると、分析は止まります（[対処方法](docs/runtime-controls.md#files-that-stop-source-analysis)）。

レシピを指定して始めるrunの対象コミットは、**2,000ファイル、合計16 MiB** までです。内容が同じファイルも、パスごとに数えます。検査する時期は[リファレンス](docs/reference-ja.md#対象コミットの容量の検査)にあります。

macOSとLinuxで動きます。WindowsではWSLを使います。ただし、0.15.0の動作を確認した環境はLinuxだけです。0.16.0、0.17.0、0.17.1、0.17.2の動作確認の結果は、まだ記録していません。0.17.4で確かめた範囲は[0.17.4で確かめたこと](docs/compatibility.md#0174で確かめたこと)にあります（[全体の確認結果](docs/compatibility.md)、[対応環境](docs/runtime-controls.md#platforms)）。

## クイックスタート

リポジトリをcloneし、工程の一覧と必要なツールの状態を確認します。ここではモデルにデータを送りません。

事前診断（`factory_doctor.py`）は、Docker CLIの接続先がローカルのDockerデーモンのとき、デーモンに接続して版を確かめます。専用の隔離環境でのみ実行し、共有Macでは省いてください。

```sh
git clone https://github.com/yoshidashingo/factory.git
cd factory
python3 plugins/factory/launcher/factory workflow
# 専用の隔離環境でのみ実行
python3 -I -S -B scripts/factory_doctor.py --json
```

次に、アプリを分析します。以下の `factory` と `scripts/` のコマンドは、factoryをcloneしたディレクトリで実行し、`--repo` に対象のアプリを指定します。

> **`--allow-model-data` は、モデルへのデータ送信に同意する指定です。** 送るデータには、コミット済みのソースコード、Issueの本文、質問への回答が含まれます。既定ではCodex CLIを使います。Claude Codeを使う場合は、`--allow-model-data` を付けるすべてのコマンドに `--agent-runtime claude-code` も付けてください。組織がClaude Codeのhookを管理している環境では、hookが送信内容を受け取れるため、Claude Codeを使わないでください。詳しくは[モデルの実行環境](docs/runtime-controls.md#agent-runtime)を参照してください。レビューが不合格にした工程は[自動で直して再レビューする](docs/runtime-controls.md#automatic-repair)ため、`requirements`、`spec`、`implement` は1つの工程で最大3回まで試行し、各回で作業役とレビュー役が別々にモデルへリクエストを送ります。`--no-auto-repair` を付けると `BLOCK` で止まります。

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --through graph --allow-model-data
```

定義、参照、依存関係をまとめたソースグラフを作って止まります。このとき、アプリのリポジトリに `codekb/graphs/graph.json` をステージします。出力された `run_id` を使って、グラフを検索できます。

```sh
python3 plugins/factory/launcher/factory graph query \
  --repo /path/to/application --run RUN_ID checkout
```

## 空のプロジェクトから始める

コードが1行もない状態から作る手順です。例では、最初に `price.py` と `app.py` を作ります。

1. **リポジトリを作り、`README.md` を書きます。** 書くのは、アプリの目的、使う人、最初に作る機能、まだ決めていないことの4つです。決めていないことは「未決」と書きます。

   ```sh
   git init /path/to/my-app
   ```

2. **初期ファイルを用意して、最初のコミットを作ります。** `scaffold` は、コードがまだないリポジトリに足りない初期ファイルを作ります。中身は固定のひな形で、モデルは呼びません。既存のファイルは上書きも追記もしません。

   ```sh
   # 一覧を表示する。何も書かない
   python3 plugins/factory/launcher/factory scaffold --repo /path/to/my-app --language python --manifest --ci
   # 自分の端末で実行する。中身を確認し、表示されるコードを入力すると作る
   python3 plugins/factory/launcher/factory scaffold --repo /path/to/my-app --language python --manifest --ci --apply
   ```

   | 指定 | 作るファイル |
   | --- | --- |
   | いつも | `.gitignore`、`.gitattributes`、`.editorconfig`、`README.md`、`AGENTS.md`、`CLAUDE.md` |
   | `--manifest`（`--language python` か `node`） | `pyproject.toml` か `package.json` |
   | `--ci`（`--language python` か `node`） | `.github/workflows/tests.yml`（テストを実行する） |
   | `--license mit --license-holder 名前` | `LICENSE.txt` |

   `--language` は `python`、`node`、`none` です。`--apply` には指定が必要です。要らないファイルは `--skip パス` で外します。`--apply` はファイルを書くだけで、ステージもコミットもしません。内容を確認し、ファイル名を指定してコミットします。

   ```sh
   git -C /path/to/my-app add README.md .gitignore .gitattributes .editorconfig AGENTS.md CLAUDE.md pyproject.toml .github/workflows/tests.yml
   git -C /path/to/my-app commit -m "Start project"
   ```

   コミットが1つもないと、`start` は `initial_commit_required` で止まり、足りない初期ファイルを `starter_files` に表示します。

   `scaffold` を使うときの注意は次のとおりです。

   - 使えるのは、コミットがないか、コミット済みのファイルが `README.md` だけで、ほかにコードがないリポジトリです。最初のコミットに `README.md` 以外を入れたあとは使えません。`--manifest`、`--ci`、`--license` は、最初のコミットの前に指定します。
   - Gitが無視するファイルは、コードの有無の判定に入りません。無視の設定に当たるファイルは `git add` できないので、コミットの前に `git status` で確認します。
   - Pythonのテストは `tests/` の直下に置きます。`--ci` の手順は、下の階層のテストを見つけられません。
   - `--ci` を付けると、Python以外を変更する場合と、コードが `importlib.import_module` などを使う場合は、変更リスクが `high` になり、人の承認が必要です。ワークフローの `permissions:` が認証の語に当たるためです。
   - `--apply` はネイティブのWindowsでは使えません。WSLで実行します。

   次のファイルは、あとからFactoryに作らせると止まるか、承認が必要になります。最初から使う場合は、`scaffold` で作るか、人が作ってコミットします。
   - `package.json`、`pyproject.toml`、テストの設定ファイル、テストのファイル（`tests/` の中、`test_*.py` など）: 変更リスクが `high` になり、独立レビュー2件の合格と人のロールバック承認が必要です（[変更リスク](docs/change-risk.md)）。
   - `.github/`、`.claude/`、`AGENTS.md`、`CLAUDE.md`: Factoryの変更案では作れません。

   画像、フォント、PDFなどはコミットできます。バイナリのものは中身がモデルに渡らず、書き換えや削除はできません（文字だけのPDFや `.svg` は、文章としてモデルに渡ります）。それ以外のバイナリファイル（`.so`、`.zip` など）とシンボリックリンクは、コミットしないでください。1つでもあると、コードの変更はプレビューまで進めません（[ほかに止まる原因になるファイル](docs/reference-ja.md#一覧が正しくても止まるファイル)）。

3. **最初の機能を、GitHub Issueに1件書きます。** 1件で作るのは、1つの画面か1つの計算だけにします。リポジトリの `origin` は、このIssueがあるGitHubリポジトリに設定します。Issueには次の3つを書きます。
   - 新しく作るファイルの名前（例: `price.py` と `app.py`）
   - 受け入れ条件。入力と、期待する出力を組にします（例: `total(100, 3)` は `300` を返す）
   - 対象外（例: 認証、データの保存）

4. **レシピを、アプリのリポジトリの外に作ります。** 書く検査と、形式を確かめるコマンドは、[1. レシピを用意する](#1-レシピを用意する)にあります。`acceptance` の検査の `regression_paths` に、手順3で決めたファイル名をすべて書きます。まだ存在しないファイルも書きます。コミット済みのファイルのうち、作るファイルを直接または間接に使うものも書きます。HTMLやJavaScriptのように、Python、文書、データや設定のファイル（`.json`、`.toml`、`.yaml`、`.gitignore` など）のどれでもないファイルが1つでもある場合は、文書を除くすべてのファイルを書きます。データや設定のファイルも、変更する場合はこの扱いになります。1つでも足りないと、プレビューの前で止まります。詳しい条件は[`regression_paths` に書くファイル](docs/reference-ja.md#regression_paths-に書くファイル)にあります。

   ```json
   "regression_paths": ["price.py", "app.py"]
   ```

   `scaffold` で作ったファイルがある場合は、言語で違います。
   - Python: `--manifest`、`--ci`、`--license` を付けていても、作ったファイルを書き足す必要はありません。
   - Node.js（JavaScript）: 作るファイルに加えて、`.gitignore`、`.gitattributes`、`.editorconfig` と、作った場合は `package.json`、`.github/workflows/tests.yml` も書きます。`README.md`、`AGENTS.md`、`CLAUDE.md`、`LICENSE.txt` は文書なので書きません。

   `--manifest --language node` で作った `package.json` はテストコマンド（`npm test`）を宣言するので、レシピに `repository_test` も必要です。テストを実行する検査を指定するか、実行しない理由を書きます（[リポジトリのテスト](docs/runtime-controls.md#repository-tests-and-sandbox-limits)）。

   検査のコマンド（`argv`）に、作るファイルのパスを書くと、変更リスクは `high` になります。`["python3", "price.py"]` ではなく、次のように読み込んで確かめます。

   ```json
   "argv": ["python3", "-c", "from price import total; assert total(100, 3) == 300"]
   ```

   プレビューの間はネットワークを使えません。アプリが使うライブラリを入れたDockerイメージを、先に手元に用意します。

5. **[Issueからレポートまで](#issueからレポートまで)の手順2から6を実行します。** クイックスタートで作ったrunは使わず、`start --issue` で新しいrunを始めます。

6. **結果を取り込みます。** Factoryは、アプリの `codekb/` にファイルをステージします。中身を読み、残す場合はコミットします。残さない場合は、次の1行目で最後のコミットの状態に戻します。新しく作られたファイルは消えます。runの記録（`codekb/state/`）は残ります。ステージから外すだけでファイルを残すと、次のrunが `graph` で止まります（`asset_publication_failed`）。そのあとマージします。

   ```sh
   git -C /path/to/my-app restore --staged --worktree codekb
   git -C /path/to/my-app merge factory/RUN_ID
   ```

2つ目の機能からは、手順3から6を繰り返します。runはマージしたあとのコミットから始めます。`regression_paths` には、変更するファイルを直接または間接に使う既存のファイルも書きます。範囲は、次の「プロトタイプに導入する」の手順5と同じです。

この手順は、モデルの応答とDockerをテスト用の代役に置き換えて、`README.md` だけの状態から `analyze` から `report` まで進むことを確かめました。`scaffold` でファイルを作った状態からは、同じ代役で `preview` まで確かめました。実際のモデルとDockerでは確かめていません。

## プロトタイプに導入する

動く試作があり、その続きを開発する手順です。手順の番号は[導入ガイド](docs/prototype-to-production/README.md)と同じです。導入ガイドには、試作2件のコード、Issue、レシピの全文と、実行した結果があります。

1. **試作をコミットします。** Factoryが読むのは、コミット済みのファイルだけです。`.env`、鍵、顧客の情報、実データは含めません。画像、フォント、PDFなどは含められます（バイナリのものは中身がモデルに渡りません。文字だけのPDFは渡ります）。それ以外のバイナリファイルと、シンボリックリンクは含めません。1つでもあると、コードの変更はプレビューまで進めません（[ほかに止まる原因になるファイル](docs/reference-ja.md#一覧が正しくても止まるファイル)）。ファイルは名前を指定して追加し、コミットの前に中身を確認します。

   ```sh
   git -C /path/to/prototype init
   git -C /path/to/prototype add app.py progress.py
   git -C /path/to/prototype diff --cached
   git -C /path/to/prototype commit -m "Record prototype"
   ```

2. **`README.md` に、試作が何をするかを書いてコミットします。** 書くのは、各ファイルの役割、決めたこと、まだ決めていないことの3つです。

3. **ソースグラフを作ります。** 出力の `run_id` を手順6で使います。

   ```sh
   python3 plugins/factory/launcher/factory start \
     --repo /path/to/prototype --through graph --allow-model-data
   ```

4. **変更の依頼を、GitHub Issueに1件書きます。** 最初の依頼は、1つの関数か1つの画面の変更にします。変更するファイルのパス、入力と期待する出力の例、対象外を書きます。パスは、リポジトリのルートから書き、バッククォートで囲みます（例: `src/price.py`）。支払い、認証、データベースの変更は `high` になるため、最初の依頼にはしません。

5. **レシピを、試作のリポジトリの外に作ります。** `regression_paths` に、変更するファイルと、それを直接または間接に使うファイルを書きます。次のどちらかに当たる試作では、文書を除くすべてのファイルを書きます。
   - Python、文書、データや設定のファイル（`.json`、`.toml`、`.yaml`、`.gitignore` など）のどれでもないファイルがある（HTML、JavaScriptなど）
   - Pythonのコードが `eval`、`exec`、`importlib.import_module` などを呼び出す

   `.env.example` と、Next.jsの `[slug]` のようにパスに `[` を含むファイルは、`regression_paths` に書けません。これらを書く必要がある試作では、コードの変更がプレビューの前で止まります。文書の定義、書けないファイル、上限は[`regression_paths` に書くファイル](docs/reference-ja.md#regression_paths-に書くファイル)にあります。

   検査の `argv` に変更するファイルのパスを書くと、変更リスクは `high` になります。

6. **手順3のrunにIssueを結び付け、仕様まで進めます。**

   ```sh
   python3 plugins/factory/launcher/factory issue \
     --repo /path/to/prototype --run RUN_ID --issue "owner/repository#123" \
     --recipe /path/to/recipe.json --through spec --allow-model-data
   ```

7. **実装します。** [Issueからレポートまでの手順3](#3-実装する)を実行します。`high` になった場合は、[手順4](#4-高リスクの変更を承認する)で人が承認します。

8. **プレビュー、検証、報告まで進めます。** [手順5](#5-プレビュー検証報告まで進める)を実行します。

9. **人が確認して取り込みます。** [手順6](#6-結果を確認する)で結果を確認し、[空のプロジェクトから始める](#空のプロジェクトから始める)の手順6と同じ方法でマージします。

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

アプリのリポジトリの外に置きます。`static`、`acceptance`、`red_team` の検査が必要です。ソースにある `examples/cli-preview-recipe.json` はFactory自身をテストする例なので、対象のアプリに合わせて書き換えてください。配布ZIPには `examples/` は入っていません。

通常の文書だけの変更を除き、`acceptance` の検査には、影響するすべてのファイルを `regression_paths` に正確なパスで列挙します（ワイルドカードは使えません）。変更したコードに依存するファイルも含みます。不足があるとプレビューの前で止まり、レシピを直して新しいrunを始める必要があります。次のコマンドではこの不足を検出できません。書くファイルの決め方は[`regression_paths` に書くファイル](docs/reference-ja.md#regression_paths-に書くファイル)、書式は[変更リスク](docs/change-risk.md)を参照してください。

```sh
python3 -I -S -B scripts/factory_recipe_check.py \
  --repo /path/to/application --recipe /path/to/recipe.json
```

このコマンドは、レシピの書式と、現在のコミット（`HEAD`）のファイル数と容量を確かめます。未コミットの変更は調べません。出力の `accepted` が `false` のときは、`errors` の値を[リファレンス](docs/reference-ja.md#事前診断とレシピ検査のツール)で確認してください。

アプリがテストを宣言している場合（`package.json` の `scripts.test`）、レシピでは、そのテストを実行する検査を指定するか、理由を付けて免除します。`implement` は、独立レビューの前に、変更案に対してその検査を実行します。テストがより多くの資源を必要とする場合は、`sandbox` でメモリー、CPU、プロセス数、`/tmp` の上限を引き上げます。詳しくは[リポジトリのテストとサンドボックスの上限](docs/runtime-controls.md#repository-tests-and-sandbox-limits)（英語）にあります。

```json
"repository_test": {"check_id": "repository-test"},
"sandbox": {"memory_mb": 4096, "cpus": 4, "pids": 1024, "tmpfs_mb": 1024}
```

`--agent-runtime claude-code` の呼び出しは、effort `high` を指定します。[`FACTORY_CLAUDE_EFFORT`](docs/runtime-controls.md#agent-runtime)（英語）で変更できます。

### 2. 仕様を作る

レシピはこの時点で指定します。レシピなしで仕様がゲートを通過したrunは、プレビューへ進めません。

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --issue "owner/repository#123" \
  --recipe /path/to/recipe.json --through spec --allow-model-data
```

クイックスタートのrunを続ける場合は、`start` の代わりに `issue --run RUN_ID` を使います。Issueは正確なURLでも指定できます。`origin` のリポジトリにあるIssueなら `#123` でも構いません。

担当エージェントと独立レビュアーの両方が `adopt`（採用）と判定しなければ、runは止まります。Factoryが読むのは、指定したIssueと、選んだコメントだけです。JiraやBacklogは直接読めません。Issueに内容を転記する前に公開範囲を確認し、共有してよい内容だけを書いてください。詳しくは[Issue受付](docs/issue-intake.md)を参照してください。

### 3. 実装する

仕様の結果を確認してから、`--issue` を付けずに同じrunを続けます。変更案の差分とリスク評価ができます。

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through implement --allow-model-data
```

### 4. 高リスクの変更を承認する

`status` にロールバック承認が必要と表示された場合だけ行います。人が自分の端末で実行し、表示されたコードを入力してください。ロールバック計画に書く内容は[変更リスク](docs/change-risk.md)を参照してください。`recipe_required` とだけ表示された場合は、レシピを指定する手順5へ進んでください。

```sh
cat /path/to/rollback-plan.txt | python3 plugins/factory/launcher/factory approval approve \
  --repo /path/to/application --run RUN_ID --stage implement \
  --recipe /path/to/recipe.json --rollback-plan -
```

### 5. プレビュー、検証、報告まで進める

レビュー用ブランチを作り、レシピの検査をDockerで実行して、レポートを書き出します。

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through report --allow-model-data
```

### 6. 結果を確認する

レポートの場所は、`status` の `report_path` に表示されます。`serve` は手元のコンピューターからだけ見られるプレビューを開き、既定では1時間で終了します。

```sh
python3 plugins/factory/launcher/factory status --repo /path/to/application --run RUN_ID
git -C /path/to/application show factory/RUN_ID
python3 plugins/factory/launcher/factory serve \
  --repo /path/to/application --run RUN_ID --recipe /path/to/recipe.json
```

レビューに合格した結果を直したい場合は、Issueを修正して新しいrunを始めてください。

## Claude CodeやCodexから使う

使うクライアントに、GitHubのリポジトリを登録します。版番号が上がったあとは、更新コマンドで新しい版が入ります。入るのは、更新コマンドを実行した時点の `main` ブランチの内容です。

**Claude Code**

インストール:

```sh
claude plugin marketplace add https://github.com/yoshidashingo/factory.git --scope user
claude plugin install factory@factory --scope user --yes
```

更新:

```sh
claude plugin marketplace update factory
claude plugin update factory@factory --scope user
```

**Codex**

インストール:

```sh
codex plugin marketplace add https://github.com/yoshidashingo/factory.git
codex plugin add factory@factory
```

更新:

```sh
codex plugin marketplace upgrade factory
codex plugin add factory@factory
```

**起動スクリプトを直接呼んでいる場合:** 0.18.8より後の版で、場所が `plugins/factory/bin/factory` から `plugins/factory/launcher/factory` に変わります。インストール先のパスを指すスクリプトや手順は、書き換えてください。claude.ai（デスクトップアプリを含む）が、直下に `bin/` があるプラグインを受け付けないためです。Claude Codeがプラグインの `factory` を `PATH` に加えることもなくなります。

**0.17.x以前を導入している場合:** 0.18.0でマーケットプレイス名を `dark-factory` から `factory` に変えたため、上の更新コマンドでは移れません。使っているクライアントごとに、一度削除してから入れ直してください。保存したデータと鍵の場所は変わりません。ただし、0.17.xで変更リスクが `medium` か `high` と判定されたrunは、previewや配信に進めないため、新しいrunを始めてください（[変更リスク](docs/change-risk.md)）。

```sh
claude plugin uninstall factory@dark-factory --scope user
claude plugin marketplace remove dark-factory
claude plugin marketplace add https://github.com/yoshidashingo/factory.git --scope user
claude plugin install factory@factory --scope user --yes
```

```sh
codex plugin remove factory@dark-factory
codex plugin marketplace remove dark-factory
codex plugin marketplace add https://github.com/yoshidashingo/factory.git
codex plugin add factory@factory
```

インストールや更新のあとは、実行中のセッションを再起動してください。

同じ版番号のまま `main` の変更を取り込む方法、ローカルのフォルダーから切り替える方法、ローカルのcloneやリリースZIPから入れる方法は、[リファレンス](docs/reference-ja.md#プラグインの導入と更新の補足)にあります。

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

OpenCode v2.7.0の実際のCLIで、0.17.4の新規導入、更新、8つのスキルの読み込みを確かめました。環境はLinux x86_64とmacOS arm64です。更新元には、公開前の0.17.4のビルドを使いました。**スキルを呼び出してモデルに実行させることは、確かめていません**（[確認結果](docs/compatibility.md#0174で確かめたこと)）。

[OpenCode v2.7.0](https://github.com/anomalyco/opencode/releases/tag/v2.7.0)向けに、8つの[ローカルスキル](https://opencode.ai/docs/skills/)とFactory CLIを配布します。モデルを使う工程の実行先はCodex CLIまたはClaude Codeです。`.agents/skills` や `.claude/skills` にある互換スキルをOpenCodeが見つけただけでは、この版のFactoryを導入したことにはなりません。

1. [配布物の確認・導入手順](docs/packaging.md#install-the-opencode-package)に従い、[リリース](https://github.com/yoshidashingo/factory/releases)にある `factory-opencode.zip` と付属のprovenanceを、信頼できるリリースの版・コミット・SHA-256と照合します。対象アプリの外に、版ごとに空のディレクトリを用意して展開します。
2. OpenCodeの `opencode.json` または `opencode.jsonc` の `skills` 配列に、展開先の `plugins/factory/skills` の**絶対パス**を1件だけ追加します。既存の設定を残してください。ローカルZIPには `opencode plugin add` や `plugin update` は使いません。
3. OpenCodeを再起動し、8つのIDがこの導入先を指すことを確認します。信頼できるプロジェクトで、既存のrun IDを指定して `@factory-status` に状態確認を依頼できます。上の表のほかのスキルも `factory:` を `@factory-` に置き換えて呼べます。
4. 更新時は新版を確認して別のディレクトリに展開し、該当する設定1件だけを差し替えます。再起動後に読込先を再確認してください。旧版のフォルダーを残しておけば、設定を戻して切り戻せます。

## 機能一覧

ガイドの多くは日本語です。英語のものには**（英語）**と付けています。

### runに組み込まれている機能

その工程に進むと、必ず働きます。

| 機能 | すること | 詳しく |
| --- | --- | --- |
| コードグラフ | 固定したコミットを静的に読み、ファイルと依存関係の地図を作ります。コードの依存を追えるのはPythonだけです。 | [コードグラフ](docs/features-ja.md#コードグラフ) |
| Issueの採否判定 | 作り始める前に、採用・保留・却下を決めます。担当と独立レビュアーの両方が採用としたときだけ進みます。 | [Issue受付](docs/issue-intake.md)（英語） |
| 要件の質問 | 振る舞いや受け入れ条件に重要な不明点があると止まり、選択肢と推奨案を添えて1問ずつ尋ねます。回答すると、同じrunを再開できます。 | [要件の確認と再開](docs/clarification.md) |
| 独立レビュー | 8工程すべての結果を、作成者とは別のレビュアーが判定します。 | [安全と承認](#安全と承認) |
| 変更リスク | 影響範囲から危険度を決め、高いほど条件を増やします。影響を調べきれない（`unknown`）と判定した変更は、承認しても進みません。 | [変更リスクとゲート](docs/change-risk.md) |
| 人の承認 | 高リスクの変更の承認や質問への回答は、本人の端末に表示されるコードで確かめます。 | [安全と承認](#安全と承認) |
| 隔離したプレビューと検査 | ネットワークを使わないDockerで変更後のアプリを起動し、レシピの検査を実行します。 | [実行時の制御](docs/runtime-controls.md)（英語） |
| 再開と再試行 | runの状態を保存し、止まったところから再開します。1つの工程を試せるのは3回までです。 | [再試行の条件](docs/runtime-controls.md#timeouts-attempts-and-progress)（英語） |

### 必要なときに使う機能

指定したとき、または別のコマンドを実行したときだけ働きます。

| 機能 | すること | 詳しく |
| --- | --- | --- |
| エージェントから使うスキル | Claude Code、Codex、OpenCodeから、8つのスキルで `factory` コマンドを呼び出します。モデルを使う工程は、Codex CLIかClaude Codeで動きます。 | [Claude CodeとCodex](#claude-codeやcodexから使う)、[OpenCode](#opencode) |
| モデルの実行環境 | Codex CLI（既定）かClaude Codeを選びます。工程ごとの制限時間も変えられます。Codexのeffortは`FACTORY_CODEX_EFFORT`で変えられます（既定は`high`。この変数がない版（0.18.6まで）は、`max`以外で記録したrunを読めません。runのすべてのコマンドに`FACTORY_CODEX_EFFORT=max`を付けると、この理由はなくなります。0.17.2までの版は`codex-default`の記録も読めません）。 | [モデルの実行環境](docs/runtime-controls.md#agent-runtime)（英語） |
| CodeKB | リポジトリを説明する9つの文書を作り、レビューして保存します。コードとの乖離も検知できます。 | [概要と乖離検知](docs/features-ja.md#codekb)、[CodeKB](docs/codekb.md) |
| 依頼の分割とドメイン知識 | 根拠のある用語や規則を保存し、依頼を依存関係のあるIssueの案に分けます。GitHubには何も作りません。 | [ドメイン知識](docs/domain-workflow.md) |
| ローカルのキュー | 複数のIssueを依存関係の順に処理します。止まったrunは確認のために保留し、関係のないIssueの処理は続けます。モデルへの送信の同意と人の承認は、通常どおり必要です。 | [自動処理](docs/issue-intake.md#automatic-dispatch)（英語） |
| 業務ルール | 型付きの業務ルールを承認し、検査します。 | [業務ルール](docs/business-rules.md) |
| 受け入れの根拠と期待値 | 条件ごとの確認状況を示し、実装の前に期待値を固定します。検査が要件違反に気づくかも確かめられます。 | [受け入れの根拠](docs/acceptance-evidence.md) |
| 追跡の照会 | 要求、業務知識、実装の対応をたどります。 | [追跡の照会](docs/traceability.md) |
| 受け渡し記録 | 検証の受領記録と、オフラインのDraft PR計画を作ります。指示すると、合格したrunをPull Requestにします。 | [受け渡し記録](docs/delivery.md)（英語） |
| 振り返りと改善候補 | 人の操作を記録し、runを振り返って改善候補を残します。 | [runの振り返りと改善候補](docs/run-review.md) |
| ソースと知識のツール | 固定したコミットを読み取り、影響を確認し、知識を記録します。 | [ソースグラフとツール](docs/source-tools.md)（英語） |
| 根拠情報の事前取得 | 分析レビューに先に渡すファイルを学習します。既定では無効です。 | [根拠情報の事前取得](docs/evidence-learning.md)（英語） |
| 運用コマンド | 事前診断、レシピの検査、runの一覧、メトリクスを表示します。 | [運用コマンド](docs/operator-tools.md) |
| 自己ホスト | Factory自身の変更候補を作ります。独立検証して昇格する手順もあります。 | [自己ホスト運用](docs/self-hosting.md)、[自己ホスト移行](docs/self-host-migration.md) |

`factory` のサブコマンドと、Factoryが書き込む場所は[リファレンス](docs/reference-ja.md)にあります。

## runが止まったら

まず `status` を確認します。`stop_gate.reason` に止まった理由が出ます。`next_action`（`stop_gate` の中か、出力の最上位）がある場合は、下の表より優先して従ってください。`status` は状態を読むだけで、runの再開や承認はしません。

| 状況 | すること |
| --- | --- |
| **レビューの回答を読み切れなかった**（`guidance_code` が `review_unread`） | 再試行や `issue-release` をせず、runは止めたままにします。判定が `BLOCK` だった可能性があります。新しいrunは、この判定も未解決の指摘も引き継がないため、安全な復旧にはなりません（[詳細](docs/runtime-controls.md#retry-reviews)）。 |
| **質問への回答を待っている** | 人が自分の端末で回答してから、同じrunを元の範囲で再開します（下記）。 |
| **レビューが `BLOCK` になった** | `requirements`、`spec`、`implement` は[自動で直します](docs/runtime-controls.md#automatic-repair)。それが止まったら、原因を直してから、条件を確認してその工程を再実行します（下記）。 |
| **Issueが `hold`（保留）になった** | 人が `issue-release` で解除し、そのあと改めて判定を依頼します。解除だけでは先へ進みません（[Issue受付](docs/issue-intake.md)）。 |
| **アプリのコミットが進んだ** | runの対象は開始時のコミットのままです。新しいコミットを対象にするには、新しいrunを始めてください。 |

停止コードの一覧と、`status.acceptance_mapping` の読み方は[リファレンス](docs/reference-ja.md#エラーと停止理由の一覧)にあります。

### 質問に回答して再開する

- `clarify show` で質問を確認し、`clarify answer` で回答します（[要件の確認と再開](docs/clarification.md)）。
- 元が単独の `stage requirements` だった場合は、同じrunでその工程だけを再実行します。
- それ以外は `start --run RUN_ID` を使います。`--through` は元の値に揃え、指定していなかった場合は省略します。`--issue` は付けません。
- `--recipe`、`--self-host-grant`、`--agent-runtime` は元の指定に揃えます。`--no-auto-repair` を付けていた場合は、もう一度付けます（runには保存されません）。`--allow-model-data` は、すでにある同意が同じ操作を対象にする場合だけ付けます。
- 質問は1回のrunで最大6問です。選択肢と推奨案を添えて、1問ずつ尋ねます。質問するのは、重要な振る舞い、受け入れ条件、製品として許すかどうかが決まらないときと、根拠の資料どうしが矛盾するときです。軽微な曖昧さは、理由を付けた仮定として記録します。重要か軽微かはモデルが判断します。モデルが気づかなかった曖昧さは、記録に残りません。

### `BLOCK` のあとに再実行する

[自動の修正](docs/runtime-controls.md#automatic-repair)が止まった後か、`--no-auto-repair` を付けて実行した場合の手順です。`--retry-reason` は `start` ではなく `stage` に付けます。`requirements`、`spec`、`implement` の不合格は、理由なしで再実行すると、自動で直すか、直せない理由を記録します。

```sh
python3 plugins/factory/launcher/factory stage STAGE \
  --repo /path/to/application --run RUN_ID \
  --retry-reason review_feedback_applied --allow-model-data
```

- runを始めたときに `--recipe`、`--holdout-scenario`、`--agent-runtime`、`--agent-timeout`、`--self-host-grant`、`--no-auto-repair` を付けた場合は、同じ指定を付けてください。`--no-auto-repair` を付けないと、新しい `BLOCK` はまた自動で直されます。
- 理由は固定の値から選びます。`status` の `stages.STAGE.history` で最後の `blocked` を見て、`feedback_ids` か `failed_check_ids` にIDがあれば `review_feedback_applied`、どちらもなければ `independent_evidence_added` を使います。
- `implement` が、受け入れ条件との不一致か、`stop_gate.failure_class` が `edit_rejected` の拒否で止まったときは、`status` の `stages.implement.diagnostic` で、合わなかった条件か、拒否した規則を確認します（[読み方](docs/reference-ja.md#stagesimplementdiagnostic-の読み方)）。
- 成果物が `BLOCK` されたものと同じままなら、再レビューされずに止まります。理由の指定がない、または合わない場合も止まります。
- `preview` は、承認済みの実装から同じ候補を作り直します。レビュアーだけが不合格にした場合は、再実行せずに新しいrunを始めてください。検査が失敗した場合は、原因が環境にあって直したときに限り、`--retry-reason environment_recovered` で再実行します（[詳細](docs/runtime-controls.md#timeouts-attempts-and-progress)）。
- 1つの工程を試せるのは、1回のrunで3回までです。上のように止まった場合も1回に数えます。
- レポートは保存済みの記録から作るため、記録が同じなら内容も同じです。`BLOCK` になった `report` は再実行せず、新しいrunを始めてください（[例外](docs/runtime-controls.md#timeouts-attempts-and-progress)）。
- 次のレビュアーが、以前の `BLOCK` と、IDが記録された指摘をすべて解消済みと判定するまで、先へ進めません。[IDが記録されない指摘](docs/runtime-controls.md#retry-reviews)もあります。

## 安全と承認

- **独立レビュー**: すべての工程の結果を、作成者とは別のレビュアーが評価します。次の工程へ進む前に、必要な検査も実行します。
- **人の承認**: 工程の承認、`hold` の解除、質問への回答、ドメイン知識とCodeKBの保存、独立した期待値の確定、介入の記録、改善候補の判断、キューの項目の中止では、本人の端末に表示される一度限りのコードを入力します。これは手続き上の統制で、認証ではありません。擬似端末を操作するプロセスなら回答できてしまうため、エージェントには実行させないでください。
- **変更リスク**: 中リスク以上では、影響するすべてのファイルに受け入れテストを対応付ける必要があります。高リスクでは、さらに独立レビュー2件の合格とロールバック承認が必要です。支払い、認証、データベース、テスト、検査やCIの設定、エージェント向け指示書の変更は高リスクです。`unknown`（不明）の場合はプレビューの前で止まり、承認しても先へ進めません。リスクは、変更したファイルと影響を受けるファイルのパスと内容、レシピの検査が指定するパスを、決まった規則に照らして判定します。規則にない危険は検出しないため、低い判定は安全の証明になりません（[変更リスク](docs/change-risk.md)）。
- **モデルのツール**: Codexでは、禁止したツールが無効になっていることを確かめてからデータを送ります。Claude Codeでは、ツールなしの実行を指定し、ツールが使われていれば応答を拒否します。
- **認証情報**: 検出できるのは、`.env` や `*.pem` のような決まった名前、秘密鍵の見出し、GitHub・Slack・AWSなどの既知のトークンの形式、`password="…"` のような引用符付きの代入だけです。それ以外の形で書いた秘密情報は検出しません。
- **Docker**: プレビューは、ネットワークを使わず、root以外のユーザーで、読み取り専用のコピーを使って実行します。Factoryがイメージを取得したり、リモートのDockerに接続したりすることはありません。

## ガイド

機能ごとのガイドは[機能一覧](#機能一覧)から開けます。

### 仕組みを知る

| ガイド | 内容 |
| --- | --- |
| [大原則](docs/principles-ja.md) | なぜこの作りなのか。取り入れた考え方と、その出どころ |
| [仕組みと主な機能](docs/features-ja.md) | 全体の図、工程ごとの条件、コードグラフ、CodeKBと乖離検知の設定例 |
| [リファレンス](docs/reference-ja.md) | コマンド、停止コード、`regression_paths` に書くファイル、書き込む場所、コードの場所 |
| [ソフトウェアファクトリーの定義](docs/software-factory-definition.md) | StrongDM、Sonar、Hassanらの定義の比較 |
| [LeanとDafnyの比較](docs/lean-and-dafny.md) | 形式検証の道具の選び方 |

### はじめて使う

| ガイド | 内容 |
| --- | --- |
| [依頼の始め方](docs/entry-points.md) | 依頼の種類ごとの入口と、扱わない範囲 |
| [Factory導入ガイド](docs/prototype-to-production/README.md) | [プロトタイプに導入する](#プロトタイプに導入する)手順の詳細。試作2件のコードと実行結果 |

### 検証と配布

| ガイド | 内容 |
| --- | --- |
| [検証範囲](docs/verification.md) | 過去の版の検証記録 |
| [ローカルCIの契約](docs/local-ci-contract.md) | 同じ検証を手元で再現する |
| [評価用コーパス](docs/evaluation.md) | 固定した小さな変更例による評価 |
| [Leanモデルの境界](docs/lean.md) | 形式化した範囲（Lean 4.31.0が必要） |
| [Issue別の実装対応](docs/issue-coverage.md) | Issueごとのファイルとテストの索引 |
| [互換性の確認結果](docs/compatibility.md) | 導入と更新を確かめた環境 |
| [配布物の作成](docs/packaging.md)（英語） | 配布ZIPの作り方と、OpenCode用ZIPの確認・導入 |
| [版管理](docs/release-versioning.md)（英語） | 版番号と配布物の来歴 |

## ライセンス

Factoryは[MITライセンス](LICENSE)で公開しています。
