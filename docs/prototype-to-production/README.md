# プロトタイプから本番への移行ガイド

動くプロトタイプの挙動を確認し、移行先の要件と検証条件を整え、
dark-factory でレビュー可能な変更案を作ります。
本番への反映には移行先の運用手順と承認が必要です。

## 7段階の全体像

| 段階 | 入力 | 成果物 | 次への引継ぎ | 演習と本番作業 |
| --- | --- | --- | --- | --- |
| 1 プロトタイプ把握 | コード、実行例 | 挙動と根拠 | 確認した版と未確認事項 | 演習はデモ。本番は安全な環境で再現 |
| 2 ナレッジベース化 | 固定版、依存関係 | グラフ、確認済み知識 | 根拠の場所と適用範囲 | 演習は手書き整理とグラフ。本番は担当者が根拠を確認 |
| 3 本番向け要件 | 知識、業務判断 | 要件、受け入れ条件 | 未決事項と合意内容 | 演習は記入と見本照合。本番は業務責任者が判断 |
| 4 変更対象・指示 | 移行先、Issue | 対象と変更指示 | 既存利用側の契約、検査条件 | 演習は模擬 Issue。本番は正式な変更依頼 |
| 5 生成・検証 | 固定版、承認したレシピ | 候補、検査結果 | 候補コミットと停止理由 | 演習はローカル検証。本番は隔離環境で検査 |
| 6 人の確認 | 差分、検査、リスク | レビュー判断 | 承認記録と残るリスク | 演習は見本と比較。本番は担当者が承認 |
| 7 本番化準備 | 承認済み候補、運用計画 | 配備・監視・切戻し計画 | 実施責任者と判断基準 | 演習は計画まで。本番配備は別作業 |

## 自分の案件に置き換える

以下の引用枠はプラグインとの会話に貼る依頼文です。
コード枠はシェルで実行する CLI の例です。どちらか一方を選びます。
各段階の依頼文を案件の値に書き換えてください。

| 置換する値 | 演習での値 |
| --- | --- |
| 〈プロトタイプの絶対パス〉 | 演習ルートの prototype |
| 〈移行先の絶対パス〉 | 演習ルートの work |
| 〈run ID〉 | 対象リポジトリの出力にある run_id |
| 〈変更依頼〉 | example/field-master#1 の模擬 Issue |
| 〈レシピの絶対パス〉 | 演習ルートの recipe.json |
| 〈調査語〉 | logic.py |

プロトタイプを開いて調査し、移行先を開いて変更を開始します。
それぞれのコミットと run を区別してください。
一般の会話で行う要件整理や人の承認はプラグインの自動操作に含まれません。
factory:graph は既存 run のグラフを参照します。
factory:issue は既存 run に指定した Issue を結び付けます。
移行先に run がない場合は factory:start から開始します。
CLI の --issue-fixture は架空の演習に限定してください。

## 演習の準備

[PDF](guide.pdf) と [HTML](guide.html) は本ガイドの閲覧用です。
[演習 ZIP](field-master-lab.zip) を展開し、field-master-lab 内を
作業ディレクトリにしてください。[演習ファイル](field-master-lab/) と
[検証記録](verification.md) も参照できます。

Git、Python 3.11 以降、Codex CLI 0.162.1 を用意します。
Claude Code から導入する場合もモデル実行には Codex CLI が必要です。
プレビューと検証にはローカル Docker Engine とレシピ指定の既存イメージが
必要です。利用環境とイメージは recipe.json と公開版の説明で確認してください。
モデルを使う工程では、送信先と送信する内容を確認して明示的に同意します。
秘密情報、顧客情報、実データは演習にも入力しないでください。

### 展開して作業ディレクトリへ移動

ZIP を新しい Git 管理外のフォルダーへ展開します。
ターミナルで展開先へ移動し、次のコマンドを実行してください。

```sh
cd field-master-lab
pwd
ls -la
```

`prototype/` と `issue.json` が表示されることを確認します。
以降のコマンドはこのディレクトリから実行します。

### 公開版の導入と確認

以下は演習ルートから実行します。公開版の取得とモデル実行には
ネットワーク接続が必要です。既に同名ディレクトリがある場合は停止し、
新しい演習ディレクトリを用意してください。

```sh
pwd
ls -la
git config user.name
git config user.email
codex --version
codex login status
docker image inspect python:3.12-slim

git clone --depth 1 --branch v0.14.11 \
  https://github.com/yoshidashingo/dark-factory.git dark-factory
git -C dark-factory describe --tags --exact-match
python3 --version
git --version
F="$PWD/dark-factory/plugins/factory/bin/factory"
APP="$PWD/work"
R="$PWD/recipe.json"
test -f "$F" && python3 "$F" workflow
```

演習ルートは既存 Git リポジトリの外に置きます。
Git の名前とメールは端末内だけで確認し、共有しないでください。
必要な環境やイメージがない場合は停止し、許可された方法で準備します。
Docker が使えない場合やモデル実行が時間切れの場合は、まず次の
モデル不要の見本確認で演習を続けられます。
実行前に同梱の `candidate/logic.py` を読み、内容を確認してください。

```sh
python3 -B check_sample.py candidate
```
タグが v0.14.11 と一致しなければ先へ進みません。
同じシェルで続けると変数を再利用できます。
新しいタブでは演習ルートへ戻り、F、APP、R と必要な run ID を
再設定します。
手順は macOS で実測しています。Windows 実機は未検証です。
Windows では Git Bash 等の対応するシェルを使い、パスを引用してください。
PowerShell では変数代入と改行の書式を読み替えます。

### プラグインから使う場合

Codex では dark-factory のルートで次を実行して登録します。
既存登録がある場合は登録元と版を先に確認してください。

```sh
cd dark-factory
codex plugin marketplace add "$PWD"
codex plugin add factory@dark-factory
cd ..
```

Claude Code で登録する場合は dark-factory のルートで次を実行します。

```sh
cd dark-factory
claude plugin marketplace add "$PWD" --scope user
claude plugin install factory@dark-factory --scope user --yes
cd ..
```

対象アプリを開いて factory:start、factory:graph、factory:issue、
factory:status を依頼できます。以下の各段階には依頼文と CLI の例を示します。
依頼文には対象パスと停止位置を必ず含めます。
プラグインは工程を実行します。要件の判断、レシピ作成と承認は人が行います。
CLI の例とプラグインの依頼を同じ run に重ねて実行する必要はありません。

## 1 プロトタイプ把握

### 操作対象と手順

prototype/logic.py と prototype/demo.py を読み、デモを実行します。
現行設定名は「1日の予算・配信地域」です。入力と出力を記録してください。
グラフはコミット済みファイルを対象とするため、演習用リポジトリを作ります。
既存の .git がある場合は初期化せず、対象とコミットを確認してください。
対象の run が既にある場合は、その ID を確認して再利用し、
初期化と新規開始を繰り返しません。

```sh
(
  set -e
  python3 -B prototype/demo.py
  test ! -e prototype/.git
  git -C prototype init
  git -C prototype -c core.autocrlf=false add logic.py demo.py
  git -C prototype commit -m "Record prototype"
)
```

コミットには Git の user.name と user.email が必要です。
未設定なら組織の手順に従い対象リポジトリで設定します。失敗したら設定を確認し、
個人情報を含む値を共有しないでください。

### 入力例と期待結果

以下の master と review は移行後の仮の目標です。
現行コードの実行結果は後述のリストだけです。
今回の入力は「配信地域・入札戦略・入札戦略」です。
マスターは「1日の予算」「入札戦略」「配信地域」、
確認対象は「1日の予算」です。現行コードの出力は ['入札戦略', '配信地域'] です。
「1日の予算」は消え、辞書や review はまだありません。
順序、重複、未指定項目を観察します。
実行結果と期待する本番動作が違う場合は、その差を記録します。

### 依頼文と停止条件

> factory:start 対象は〈プロトタイプの絶対パス〉です。演習では prototype を開きます。
> コミット済みコードを分析し、ソースグラフまでで停止してください。
> 現行設定と今回の入力の挙動を根拠付きで示してください。

モデル送信に同意した場合の CLI は次のとおりです。

```sh
python3 "$F" start --repo "$PWD/prototype" \
  --through graph --allow-model-data
```

出力の run_id を記録します。未コミットの変更はグラフに入りません。
デモ失敗、版の不一致、送信への同意不足では停止してください。

## 2 ナレッジベース化

### 操作対象と手順

前段の run_id を PROTO_RUN に設定します。移行先の RUN と分けます。グラフで定義、参照、依存関係を
確認し、knowledge.md に事実と出典、推測、未確認事項を分けて記入します。
グラフは静的な根拠の手掛かりです。動的な呼び出しは原文と実行で確認します。

```sh
PROTO_RUN=実際のプロトタイプのrun_id
python3 "$F" graph query --repo "$PWD/prototype" \
  --run "$PROTO_RUN" logic.py
python3 "$F" graph export --repo "$PWD/prototype" --run "$PROTO_RUN"
```

### 入力例と期待結果

「重複した入札戦略の扱い」を調べ、コードの該当行とデモ結果を記録します。
演習の query.hit_count は 1、hits[0].node.path は logic.py です。
demo.py:1 から logic.py への imports は python-import / INFERRED として
示されます。固定コミットとファイルを照合してください。知識の記録は人が
確認してから承認します。検索結果が空でも依存関係がないとは断定しません。

### 依頼文と停止条件

> factory:graph 対象は〈プロトタイプの絶対パス〉、run は〈run ID〉です。
> 〈調査語〉を検索し、固定版と根拠のある参照を示してください。
> 推測と未確認事項を分け、コードは変更しないでください。

根拠が見つからない場合は knowledge.md に未確認と記載し、
原文を確認するまで業務ルールとして確定しません。

### 根拠を指示に移す

knowledge.md の記録から、次の対応を人が確認します。

| 根拠 | 仮説 | 要件と具体的な指示 | 検査 | 人の判断 |
| --- | --- | --- | --- | --- |
| F1 取得値だけを返す | H1 未取得項目を残す必要がある | R1 master は和集合、review は現行から今回取得した項目を引いた差集合（1日の予算） | reconcile | 業務責任者が保持方針を決定 |
| F3 既存テストは追加と重複を確認 | H1 の適用に伴い契約が変わる | R3 通常は master に入札戦略を追加、空取得は全現行を review に残す。再実行は master と review が一致するテストを書く | unit-cases | 利用側担当者が移行を確認 |

実際の ID と根拠は knowledge.md に照合してください。
プロトタイプを開いた通常の会話では、次のように依頼できます。

> 〈プロトタイプの絶対パス〉の固定版を読み、〈調査語〉の定義、
> 呼び出し元、入力と出力を行番号付きで整理してください。
> 確認できた事実と仮説を分け、knowledge.md の形式で案を示してください。
> 外部資料は入力許可を確認できたものだけ参照し、ファイルは変更しないでください。

人が内容を確認して知識を確定します。実案件の移行先では既存ファイルを
複製せず、対象の現状と差分を確認してから変更指示に根拠を添えます。

### グラフ、知識記録、Markdown の渡し方

| 種類 | 工程への渡り方 | 人が行うこと |
| --- | --- | --- |
| ソースグラフ | 固定コミットの構造と参照を示します。要件工程は選ばれた固定版のファイルとグラフ概要を使います。 | 原文と版を確認し、重要な根拠を Issue に書きます。 |
| fact / rule | `knowledge facts add` と `rules add` は Git 管理領域に承認記録を保存します。記録だけでは通常の要件・実装へ自動反映されません。 | 記録を読み、決定した内容と出典を Issue に移します。 |
| リポジトリ内 Markdown | 対象リポジトリの固定コミットに含まれ、工程の参照対象に選ばれた場合に内容が渡ります。未コミットの編集や別リポジトリの文書は対象外です。 | 文書をレビューしてコミットし、Issue に相対パス、版、必要な記述を明記します。 |

型付き業務ルールの機能は、単一返金の金額を通貨の最小単位で比較する
上限判定に限られます。任意の日本語ルールや演習の要確認方針を
自動化する機能ではありません。
利用する場合は、同じ Issue、system、revision、許可パスに対応する
`machine-rules add` の明示承認とレシピ内の acceptance check の指定が必要です。
対象の根拠と依存パスを許可範囲に含め、鮮度を確認してください。
詳しい操作は公開版の `docs/business-rules.md` にあります。
通常の演習では型付き binding は作らず、確認した内容を Issue に移します。

任意でプロトタイプの事実を記録する場合は、公開版の CLI で次を使います。
事実の出典を確認し、仮ルールを記録することについて責任者の明示承認を
得た場合だけ実行します。仮ルールの業務上の採否は別途判断してください。
先に人が `prototype/logic.py` の 3 行目を確認し、承認できる場合だけ実行します。
`FACT_ID` は最初の出力の完全な `id` に置き換えてください。

```sh
export PYTHONPATH="$(dirname "$(dirname "$F")")"
REV="$(git -C prototype rev-parse HEAD)"
python3 -B -m factory.knowledge facts add \
  --repo "$PWD/prototype" --system field-master --revision "$REV" \
  --path logic.py --start 3 --end 3 \
  --text 'The function returns sorted unique observed IDs.' \
  --reviewer operator --approve
FACT_ID="返されたfactの完全なID"
python3 -B -m factory.knowledge rules add \
  --repo "$PWD/prototype" --system field-master --fact-id "$FACT_ID" \
  --text 'Review current IDs missing from the latest observation.' \
  --reviewer operator --approve
```

記録を確認するときは次を使います。出力には facts と rules が含まれます。

```sh
python3 -B -m factory.knowledge facts list \
  --repo "$PWD/prototype" --system field-master --revision "$REV"
```

この rule は仮の保持方針を記録した例です。業務判断を得てから承認してください。
移行先では別の Git リポジトリになるため、記録が自動共有されません。
演習の `issue.json` の本文を確認し、実案件では根拠と合意した条件を
正式な Issue に記載します。
演習の scope 検査は移行先の全ファイルを `logic.py` と
`test_logic.py` の 2 件に限定します。ここへ `knowledge.md` を追加すると
検査が失敗します。実案件で Markdown を対象リポジトリに置く場合は、
変更前に許可範囲と検査の対象ファイルを運用者が見直してください。

## 3 本番向け要件

### 操作対象と手順

knowledge.md を使い、draft.md に要件と受け入れ条件を記入します。
先に自分で書き、見本と照合してください。重複、未知の名前、空入力、
既存利用側の戻り値を確認します。field-master/ の基準関数とテストも読みます。

### 入力例と期待結果

今回の入力で「入札戦略」を何回扱うか、確認対象の「1日の予算」を
どう扱うかを明記します。要求とテストを一対一で追えるようにし、
判断が必要な事項には決定者と根拠を付けます。実業務では責任者の合意を得ます。

### 一般の会話と人による確認

この段階は移行先をまだ開きません。以下は通常の会話への依頼例です。
Factory は外部の knowledge.md を自動で取り込みません。
確認した根拠と決定を次段の Issue に明記してください。

> knowledge.md と draft.md を読み、現行の欠落項目の扱いと
> 再実行時の master、review の期待値を要件にまとめてください。
> 根拠の場所、未決事項、受け入れ条件を分けてください。
> コード変更や Factory の実行はしないでください。

実案件では「〈承認した知識ファイル〉を読み、〈業務判断〉を踏まえて
〈変更依頼〉の受け入れ条件を整理してください」と置き換えます。
見本と照合し、業務責任者が合意した内容だけを Issue に移します。

## 4 変更対象・指示

### 操作対象と手順

移行先は prototype と別の work リポジトリにします。
移行するコードと既存利用側の基準テストを配置し、内容を照合します。

```sh
(
  set -e
  test ! -e work
  mkdir work
  cp prototype/logic.py work/
  cp field-master/test_logic.py work/
  cmp prototype/logic.py work/logic.py
  cmp field-master/test_logic.py work/test_logic.py
  (cd work && python3 -B -m unittest discover)
  git -C work init
  git -C work -c core.autocrlf=false add logic.py test_logic.py
  git -C work commit -m "Import prototype logic and baseline tests"
)
```

基準テストが失敗したら停止し、移行元とテストの前提を確認します。
cmp に差が出た場合は上書きせず、改行設定と元ファイルを確認します。
nothing to commit や想定と異なるブランチ名の場合も、対象と状態を確認します。
実案件では対象ファイル、変更禁止範囲、互換性、受け入れ条件を
通常の GitHub Issue に記載します。Jira 等から転記する場合は公開範囲を確認し、
共有可能な情報だけを移します。Factory は Jira 等を直接読みません。

### 入力例と期待結果

模擬 Issue の本文を確認してください。

```sh
python3 -c 'import json; print(json.load(open("issue.json"))["body"])'
```

同梱の candidate/ は辞書を返す reconcile と、追加・空取得・再実行を
確認するテストの見本です。見本を work にコピーして生成結果と混同しません。
演習では issue.json の example/field-master#1 を模擬 Issue として使います。
実在の Issue を検索しません。変更対象は logic.py と必要なテストを確認し、
既存利用側の互換性を別途検証します。

### 実案件の書き換え例

通常の会話で変更指示案を作る場合は次のように依頼します。

> あなたは変更依頼の整理担当です。入力は〈承認済み知識〉、
> 〈対象コード〉、〈業務判断〉です。〈変更対象ファイル〉の
> 〈関数〉について、〈期待する出力〉を満たす変更指示を作ってください。
> 〈非対象ファイル・利用側〉は変更対象から除き、互換性の確認方法、
> 〈テスト入力と期待値〉、停止条件を明記してください。
> 出力は Issue 本文案とし、コード変更や公開は行わないでください。

演習の具体例は `logic.py` の `reconcile` と `test_logic.py` を対象に、
現行と取得の和集合および現行から取得を引いた差集合を辞書で返す指示です。
実案件の GitHub Issue は対象リポジトリの `origin` と一致し、
`gh` が認証済みであることを確認します。
実 Issue を使う場合は `--issue-fixture` を外します。

```sh
python3 "$F" start --repo "$APP" \
  --issue "owner/repository#123" --through requirements \
  --allow-model-data
```

### 依頼文と停止条件

> factory:start 対象は work です。模擬 Issue example/field-master#1 と
> 〈演習ルート〉/issue.json を使い、
> 要件まで進めてください。実在の Issue の取得や公開はしないでください。
>
> 実案件への書換例は「対象は〈移行先の絶対パス〉です。
> 〈変更依頼〉を要件まで進めてください。確認済みの
> 〈レシピの絶対パス〉を使用し、停止理由を報告してください」です。

factory:issue は同じ移行先の既存 run が Issue 待ちの場合に使います。
その場合の依頼は「factory:issue 対象は〈移行先〉、run は〈run ID〉です。
〈変更依頼〉を結び付けて要件まで進めてください」とします。
新しい移行先には新しい run を作ります。演習では以下を使います。

```sh
python3 "$F" start --repo "$APP" \
  --issue "example/field-master#1" --issue-fixture "$PWD/issue.json" \
  --through requirements --allow-model-data
```

start の出力で completed_through=requirements を確認します。
その出力の 32 文字の run_id を次に設定してください。

```sh
RUN="今回の移行先の32文字のID"
python3 "$F" status --repo "$APP" --run "$RUN"
```

next_action と停止ゲートを確認します。プロトタイプの RUN は
再利用しません。Issue の採用には担当と独立レビューの一致が必要です。
hold、reject、欠けたレビューでは停止し、理由を確認します。

### 要件確認で止まった場合

status が waiting_for_clarification を示した場合は質問を表示します。

```sh
python3 "$F" clarify show --repo "$APP" --run "$RUN"
```

選択肢と根拠を確認し、回答を非公開ファイルに一行で保存します。
実際の質問 ID とファイルのパスを指定してください。
`ANSWER_FILE` に回答ファイルの絶対パスを設定します。

```sh
cat "$ANSWER_FILE" | python3 "$F" clarify answer \
  --repo "$APP" --run "$RUN" --question QUESTION_ID
python3 "$F" start --repo "$APP" --run "$RUN" \
  --through requirements --allow-model-data
```

回答は権限や承認を付与しません。Issue 判定自体が保留の場合は
質問回答とは異なります。次の停止例を確認してください。

## 5 生成・検証

F は公開版の factory 実行ファイルの絶対パスです。
コード、Issue、要件などの工程データを設定済み Codex モデルへ送ることに
同意する場合だけ、送信先と内容を確認して
--allow-model-data を指定します。

### 操作対象と手順

recipe.json は運用者が用意する検査手順です。要件通過後、仕様段階より前に内容と
実行コマンド、イメージを確認します。演習では syntax、scope、
reconcile、unit-cases、edge-cases の検査を使います。
候補生成とプレビューはローカルのレビュー用ブランチを対象に進みます。
レシピは対象リポジトリの外に置き、同じファイルを使い続けます。

```sh
python3 "$F" start --repo "$APP" --run "$RUN" \
  --through verify --recipe "$R" --allow-model-data
```

### レシピを渡す時点

仕様を作る前に `--recipe "$R"` を指定してください。
レシピなしで仕様が承認されると、`acceptance_mapping_status` は
`unevaluated` になり、受け入れ基準の `check_ids` は空です。
検査との対応が確認された状態は `evaluated` です。
評価済みの対応表でも、検査を実行するまでは合格を意味しません。
状態出力の `status.acceptance_mapping.mapping_status` と
`status.acceptance_mapping.approval` を確認してください。

仕様承認後にレシピを追加・変更した場合、同じ run の承認済み段階は
書き換えられません。`fresh_spec_approval_required` を確認したら停止し、
レシピを確認して新しい run を開始します。移行先と Issue を指定し直し、
要件、仕様のレビューと必要な人の承認を改めて行ってください。
仕様で承認済みのレシピが変わらず、再開時の指定だけを忘れた場合は、
同じレシピを指定して
再開できます。レシピを後付けして評価を省略することはできません。

### 入力例と期待結果

状態は次のコマンドで確認します。

```sh
python3 "$F" status --repo "$APP" --run "$RUN" --recipe "$R"
```

start の出力の completed_through=verify と、
status の status.stages.preview.status、
status.stages.verify.status を確認します。途中の report が pending なら
未実行の段階が残っている場合があります。完了した段階と停止理由を確認し、
両方が passed であることを確認してください。
report=pending、stop_gate.stage=report はこの到達点では正常です。
verify が通るまで検証完了と扱いません。

候補では今回の入力をマスターと確認対象に照合します。
scope、reconcile、unit-cases は同じ候補で再確認する対象です。
edge-cases は三つの ID から作る 1,600 組を検査します。
既存利用側の互換性は基準テストでも別に確認します。
recipe.json の全検査と結果を照合し、実行していない検査を合格にしません。

### 依頼文と停止条件

> factory:start 対象は〈移行先の絶対パス〉、run は〈run ID〉です。
> 承認済みの〈レシピの絶対パス〉を使い、verify まで進めてください。
> 停止ゲート、検査結果、候補コミットを報告してください。

プレビュー以降は Docker とレシピの一致が必要です。検査失敗時は
status の stop_gate と next_action を確認します。仕様確定後のレシピ追加や変更には新規 run が必要です。
既存の承認に混ぜず、必要に応じ新しい run で仕様から評価します。
モデルの失敗や試行上限では同じ run を無限に再実行しません。

## 6 人の確認

### 操作対象と手順

```sh
python3 "$F" status --repo "$APP" --run "$RUN" --recipe "$R"
git -C "$APP" diff HEAD "factory/$RUN"
python3 -B check_sample.py candidate
```

後者は内容を確認した同梱見本だけの確認です。
`check_sample.py` は対象の Python をホスト上で読み込み実行します。
生成された未知の `logic.py` をこのコマンドに渡さないでください。Factory が生成した候補の合格を示すものでは
ありません。見本の candidate/ と実際の候補の差分を読み、
既存利用側の呼び出し方、戻り値、例外、順序を確認してください。
実候補は差分を読み、承認済みレシピの隔離環境で検査してください。
追加の検査が必要なら運用者が安全なレシピを設計し、新しい run で評価します。

### 入力例と期待結果

候補コミット、基準コミット、検査結果、要件とテストの対応を確認します。
旧関数はリスト、新関数は辞書を返します。受け入れテストの更新が成功しても、
既存利用側との互換性は別途確認が必要です。
検査に通っても業務上の判断は担当者が行います。高リスクまたは不明な
変更は独立レビューとロールバック承認の条件を確認します。

### 依頼文と停止条件

> factory:status 対象は〈移行先の絶対パス〉、run は〈run ID〉です。
> 〈レシピの絶対パス〉を指定して、承認状態、検査結果、停止理由を示してください。
> 承認操作や追加実行は行わないでください。

status は読み取り専用です。承認が必要な場合は対象の成果物と
レビューを人が確認し、明示的な承認操作を行います。
差分に未確認の変更があれば承認を保留します。

## 7 本番化準備

### 操作対象と手順

検証済み候補を移行先チームへ渡すため、基準と候補の SHA、検査結果、
未解決事項、承認者を記録します。日次マスターの版と取得日時を記録し、正常な空の取得と取得失敗を区別します。
取得失敗時に空入力を渡して全項目を要確認にしないよう、上流の失敗処理を
別途設計します。配備先の設定、認証、データ移行、
権限、監視、切り戻しは移行先の手順で別途準備します。
Factory は本番配備を実行しません。

### 入力例と期待結果

配備前に担当者、承認期限、段階的な公開方法、監視指標と警報先を
決めます。エラー率や処理時間の悪化時に誰が停止し、どの版へ戻すかを
定めます。例えば日次の取得成功率が低下したら運用当番に通知し、
取得失敗が続く場合は自動更新を停止する案を作ります。
決裁者は検証結果、利用側の互換性、監視通知の試験、
切り戻し手順の確認がそろった時点で公開可否を判断します。
具体的なしきい値と判定時間は運用責任者が合意します。
演習は計画を記入したところで終了します。

### 依頼文と停止条件

> 〈候補 SHA〉を引き渡す前に、〈監視基準〉、承認者、
> 切り戻し条件と責任者を整理してください。
> 本番配備、外部公開、権限変更は実行しないでください。

承認者、監視、切り戻し手順が未確定なら配備を止めます。
候補 SHA はレビューしたコミットを識別します。レシピは検査内容を固定し、
Factory は承認済みの内容との一致を確認します。自案件では運用者が
対象ファイル、検査コマンド、実行イメージを見直し、変更時は新しい run で
仕様と検査を再評価します。
本番障害時は運用責任者の手順に従い、変更を停止し、影響を確認して
切り戻します。監視と復旧結果を記録し、再配備は改めて承認します。

## 停止例を読む

公開版 v0.14.11 の旧演習では、再実行で一致させる範囲が master だけか、
review も含む辞書全体かが未確定となり、Issue 判定が保留に
なりました。status.issue_intake.gate.allowed=false、
state=paused_for_issue_decision を確認したら先へ進みません。
next_step.action に従い根拠を見直し、新しい判定が必要な場合は
新規 run を用意します。保留を無視した実装や同じ判定の連打はしません。
今回の演習では辞書全体が一致する条件を issue.json に明記しています。

### 実案件での互換性確認

辞書を返す候補は、リストを返していた既存関数と呼び出し契約が変わります。
既存の利用側を検索し、移行方法と影響範囲を確認してください。
利用側が対象外なら、互換性を確認できるまで公開を止めます。
必要な変更は担当者と合意して別途計画し、対象範囲に含めます。

## 困ったとき

- グラフに変更が見えない場合は固定コミットと作業ツリーを確認します。
  新しい内容が必要なら新しい版で run を開始します。
- run_id、対象パス、レシピが違う場合は停止し、同じシェルの変数を
  確認します。既存 run を別リポジトリに流用しません。
- 質問待ちは clarify show で確認します。検査失敗は入力と検査条件を
  見直し、status が示す次の操作に従います。
- Docker が使えない場合はローカル Engine と指定イメージを確認します。
  リモート Docker や秘密情報を使って回避しません。
- Git の改行設定や表示差で比較が変わった場合は、差分と
  core.autocrlf を確認します。無関係なファイルを一括追加しません。
