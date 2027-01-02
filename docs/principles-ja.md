# 大原則

[English](principles.md) • 日本語

Factoryがなぜこの作りなのかを説明します。使い方は[README](../README-ja.md)、仕組みと機能は[仕組みと主な機能](features-ja.md)を参照してください。

全体を貫く考えは1つです。

> **モデルは提案する。進めるかどうかは、プログラムと、作った側とは別の判定役と、人が決める。**

モデルは、間違った内容も正しい内容と同じ調子で書きます。文章を読むだけでは見分けられません。そこで、モデルの「できました」を合格の根拠にせず、条件を満たさなければ止まるプログラムの中でモデルを使います。

## 目次

「働くとき」は、その原則の仕組みがいつ動くかを表します。**毎回**は、runがその工程に進めば必ず動きます。**選んだとき**は、利用者がオプションを付けるか、別のコマンドを実行したときだけ動きます。**開発時**は、Factory自身を開発するときに使うもので、runの中では動きません。

| 章 | 働くとき |
| --- | --- |
| **[序 どんな工場を目指すか](#序-どんな工場を目指すか)** | |
| **第1部 意図をそろえる（インテントマネジメント）** | |
| [1. 作る前に、採用・保留・却下を決める](#1-作る前に採用保留却下を決める) | 毎回 |
| [2. あいまいなら推測せず、一問ずつ問い詰める](#2-あいまいなら推測せず一問ずつ問い詰める) | 毎回 |
| [3. 大きな依頼は分け、元の意図までたどれるようにする](#3-大きな依頼は分け元の意図までたどれるようにする) | 選んだとき |
| **第2部 知識をそろえる（コードナレッジベース）** | |
| [4. 元にするコミットを固定し、変わったら新しく始める](#4-元にするコミットを固定し変わったら新しく始める) | 毎回 |
| [5. 根拠の行まで示せる知識を使い、渡せなかった部分も知らせる](#5-根拠の行まで示せる知識を使い渡せなかった部分も知らせる) | 毎回 |
| [6. リポジトリ全体の説明書を持つ](#6-リポジトリ全体の説明書を持つ) | 選んだとき |
| [7. 業務知識には承認を付け、元が変われば使わない](#7-業務知識には承認を付け元が変われば使わない) | 業務知識は選んだとき、指示文を命令として扱わないことは毎回 |
| **第3部 モデルを枠の中で働かせる（ハーネスエンジニアリング）** | |
| [8. 工程はプログラムが進め、モデルには中身だけを任せる](#8-工程はプログラムが進めモデルには中身だけを任せる) | 毎回 |
| [9. 道具と権限を渡さず、変更案だけを受け取る](#9-道具と権限を渡さず変更案だけを受け取る) | 毎回 |
| [10. 状態を外に残して再開し、やり直しに上限を置く](#10-状態を外に残して再開しやり直しに上限を置く) | 毎回 |
| **第4部 作った側とは別に確かめる（独立検証）** | |
| [11. 作った側に合格を決めさせない](#11-作った側に合格を決めさせない) | 毎回 |
| [12. 検査と期待値は実装の前に決め、変更案の外に置く](#12-検査と期待値は実装の前に決め変更案の外に置く) | 検査の固定は毎回、期待値は選んだとき |
| [13. 隔離した場所で、実際に動かして確かめる](#13-隔離した場所で実際に動かして確かめる) | 毎回 |
| [14. わざと壊した変更で、検査そのものを疑う](#14-わざと壊した変更で検査そのものを疑う) | 選んだとき |
| [15. 証明は効くところに絞り、しなかった理由も残す](#15-証明は効くところに絞りしなかった理由も残す) | 開発時 |
| **第5部 人が決めるところを残す（ヒューマン・イン・ザ・ループ）** | |
| [16. 危険が大きいほど条件を重くし、調べきれない変更は通さない](#16-危険が大きいほど条件を重くし調べきれない変更は通さない) | 毎回 |
| [17. 人の承認は本人の端末で、対象の内容に結び付ける](#17-人の承認は本人の端末で対象の内容に結び付ける) | 毎回（承認が必要なとき） |
| [18. モデルに送る前に、同意と秘密情報の検査を通す](#18-モデルに送る前に同意と秘密情報の検査を通す) | 毎回 |
| [19. 公開は人が指示したときだけにし、マージもデプロイもしない](#19-公開は人が指示したときだけにしマージもデプロイもしない) | 毎回 |
| **第6部 証拠を残し、次に生かす（フィードバックループ）** | |
| [20. 証拠は、あとから照合できる形で渡す](#20-証拠はあとから照合できる形で渡す) | 選んだとき |
| [21. 確かめた範囲だけを言い、良し悪しは固定した問題で測る](#21-確かめた範囲だけを言い良し悪しは固定した問題で測る) | 未実行を合格に数えないことは毎回、評価は開発時 |
| [22. 学びは候補にとどめ、自動でルールにしない](#22-学びは候補にとどめ自動でルールにしない) | 選んだとき |
| [23. 自分を直すときは、固定した別の実行器を使う](#23-自分を直すときは固定した別の実行器を使う) | 選んだとき |
| **付録** | |
| [A. 出どころの一覧](#a-出どころの一覧)、[B. 採らなかったもの](#b-採らなかったもの)、[C. 検討中のもの](#c-検討中のもの) | |

各部のかっこ内は、その部の内容を指す用語です。章の出どころは、それぞれの章に書いています。

## 序 どんな工場を目指すか

**ソフトウェアファクトリー**は、依頼を受け付け、エージェントが実装と検証を進め、受け入れの判断に必要な証拠と一緒に変更を送り出す仕組みです。どこまで人が関わるかは、資料によって違います。

- [StrongDM](https://factory.strongdm.ai/)は、人がコードを書かず、レビューもしない形を示しています。
- [Sonar](https://www.sonarsource.com/resources/library/what-is-an-agentic-software-factory/)は、受け入れ基準と承認方針を人が決める運用を含めています。
- [Hassanらの論文](https://arxiv.org/html/2611.21623v1)は、工程を進める条件を通常のプログラムで強制し、人が責任を持ち続けることを重視しています。

Factoryは、StrongDMの形を採りません。求める結果はIssueに、確かめる検査はレシピに、人が書きます。仕様の受け入れ条件はモデルが書き、別のセッションがレビューします。承認が必要な変更はFactoryの固定の規則で決まり、人は、承認が必要な工程を追加できます。Sonarは、リスクの低い変更なら人の承認なしで取り込む運用も認めていますが、Factoryでは、結果を取り込むかどうかを必ず人が決めます。工程は人が見ていなくても進みますが、要件の質問への回答、保留の解除、高リスクの変更の承認、結果の取り込みは、人が行います。無人で最後まで進むことより、条件を満たさないときに止まることを優先します。3つの定義の比較は[ソフトウェアファクトリーの定義](software-factory-definition.md)にあります。

最初の構想（2026-12-09）には、2つの柱がありました。根拠となるコードや文書をたどれるナレッジグラフと、厳密に確かめる性質を絞ったLeanの利用です。ほかの考え方は、公開されている製品、論文、標準と、開発中に見つけた不具合から取り入れました。

各章の項目は次のとおりです。

- **出どころ**: 元にした資料と、記録しているIssueの番号。「独自の判断」は、外部の資料にある方法ではなく、開発中の不具合、レビューの指摘、Issueの検討から決めたものです。
- **実装**: コードと詳しい文書の場所。
- **限界**: 今の実装でできないこと。

内容は2026-12-31時点の `main` に基づきます。

## 第1部 意図をそろえる

依頼を読み違えたまま作ると、検査に合格しても、頼んだものにはなりません。作り始める前に、何を、なぜ作るのかをそろえます。

### 1. 作る前に、採用・保留・却下を決める

依頼を受け取ったら、作る前に `adopt`（採用）、`hold`（保留）、`reject`（却下）のどれかを決めます。担当と独立レビュアーの両方が採用と判定したときだけ、要件の整理に進みます。すでに直っている問題や、範囲が決まっていない依頼を、実装に進めないためです。

- **出どころ**: 承認するまで更新を始めない[RenovateのDependency Dashboard](https://docs.renovatebot.com/key-concepts/dashboard/)（#3、#17）。[Jules](https://jules.google/docs/changelog/)の変更履歴も根拠に挙げています（#3）。受け入れ条件と対象外を入力するフォームは[GitHub Issue Forms](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/syntax-for-issue-forms)（#33）。
- **実装**: [`issue_intake.py`](../plugins/factory/factory/issue_intake.py)、[Issue受付](issue-intake.md)。要件と実装の両方の入口で判定を確かめます。
- **限界**: 判定の段階では、ソースを渡しません。担当が既存のコードについて書いた前提をレビュアーが確かめられず、止まった例があります（[#163](https://github.com/yoshidashingo/factory/issues/163)）。

### 2. あいまいなら推測せず、一問ずつ問い詰める

エージェントが足りない情報を推測で埋めると、依頼と違うものができあがるまで、誰も気づけません。これを防ぐため、要件の工程は次のどれかに当たると止まり、2〜4個の選択肢と推奨案を添えて一問だけ尋ねます。

- 重要な振る舞い、受け入れ条件、製品として許すかどうかが決まらない
- 根拠にした資料どうしが矛盾している

人が答えると、同じrunを再開します。まとめて聞かないのは、前の答えによって、次に決めることが変わるためです。

この聞き方はグリリング（Grilling）と呼ばれます。頼む側と作る側の意図をそろえる、インテントマネジメントの方法です。

- **出どころ**: Matt Pocock氏の[grill-meスキル](https://www.aihero.dev/skills-grill-me)。同氏は[グリリング](https://www.aihero.dev/ai-coding-dictionary/grilling)を、計画について、一度に1つの判断を、推奨案を添えて尋ねる方法と説明しています。2026-12-21に更新された説明ページによると、いまのgrill-meは、その時点で決められる質問をまとめて尋ね、一問ずつ尋ねるのは指定したときだけです。Factoryは、いつも一問ずつ尋ねます。[Thoughtworks Technology Radar](https://www.thoughtworks.com/radar/techniques/grilling)は、この技法を2026年11月にTrial（試す価値がある）に分類しました。この出どころはリポジトリに記録がなかったため、2026-12-31に開発者へ確認しました。
- **変えた点**: 質問は1回のrunで最大6問です。軽微なあいまいさは、理由を付けた仮定として記録し、runを止めません。資料が矛盾しているときは、両方の根拠を並べて示します。
- **実装**: [`clarification.py`](../plugins/factory/factory/clarification.py)、[要件の確認と再開](clarification.md)。Issueを作る前に同じ聞き方を使う `domain grill` もあります。
- **限界**: あいまいかどうかと、重要か軽微かは、モデルが判断します。見つけられなかったあいまいさは、質問にも仮定にも残りません。

### 3. 大きな依頼は分け、元の意図までたどれるようにする

1回のrunで扱える変更は12ファイルまで、1つの工程がモデルに渡すソースは8ファイルまでです（第23章の自己改修では、渡すソースも12ファイルまで）。これを超える依頼は、依存関係のあるIssueの案に分けます。

分けただけでは、どの子Issueにも入っていない要求があっても気づけません。そこで、元の依頼から要求を1つずつ取り出してIDを付けます。どの子が受け持つか、または対象外とする理由を全部の要求に書くまで、分割案は確定しません。統合したあとは、元の要求ごとに、検査で確かめたかを照会できます。

- **出どころ**: [GitHubのIssue依存関係](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies)（#20）。分割漏れの検査（#99）と、統合後の追跡（#113）は独自の判断です。
- **実装**: [`issue_refine.py`](../plugins/factory/factory/issue_refine.py)、[`split_trace.py`](../plugins/factory/factory/split_trace.py)、[ドメイン知識とIssueの具体化](domain-workflow.md)、[追跡の照会](traceability.md)。GitHubにIssueは作りません。
- **限界**: 子Issueを組み合わせた動作を検査が確かめているかどうかは、プログラムでは判定できません。人が確かめます。

## 第2部 知識をそろえる

Factoryのモデルは、自分でファイルを探せません。読めるのは、Factoryが渡した資料だけです。何を渡したのかは、Factoryが記録します。

### 4. 元にするコミットを固定し、変わったら新しく始める

runは、始めたときのコミットを最後まで使います。途中で `main` が進んでも、読むソースは変わりません。分析、レビュー、承認が、別々の版を見て行われるのを防ぐためです。新しい版を対象にするには、新しいrunを始めます。以前の承認やIssueの判定は引き継ぎません。

- **出どころ**: [GitHubのマージキュー](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)（#19）。取り込み先が進んだら、進んだあとの状態で確かめ直します。
- **実装**: [`sources.py`](../plugins/factory/factory/sources.py)、[`state.py`](../plugins/factory/factory/state.py)。`scripts/factory_issue_triage.py revalidate` で、保存したrunと今のブランチを比べられます。
- **限界**: 新しい版での作り直しは、自動では始まりません。

### 5. 根拠の行まで示せる知識を使い、渡せなかった部分も知らせる

固定したコミットから、ファイルどうしの依存関係を表す図（ソースグラフ）を作ります。それぞれの線には、コミット、ファイル、行と、「コードから直接読み取った（`EXTRACTED`）」か「推定した（`INFERRED`）」かを付けます。図はプログラムが作り、モデルが書いた説明は入れません。

1つの工程でモデルに渡すソースは、8ファイル、合計256,000バイトまでです。依頼との関係が強い順に選び、プログラムのソースが4つに満たないときは、文書を減らしてソースを足します。選んだ8ファイルのうち、バイト数の上限に入らなかったものは、名前と理由をモデルに伝えます。一部しか読んでいないモデルが、全部を読んだつもりで判断するのを防ぐためです。Issueに、リポジトリのルートからのパス（例: `src/price.py`）をバッククォートで囲んで書くと、そのファイルを優先して選びます。ただし、入らなくてもrunは止まりません。`src/` のようなディレクトリか、`src/**/*.py` のようなグロブで書いた範囲は、全部を渡せなければrunが止まります。`--workspace` を付けて作ったrunでは、`implement` の工程に、作業役が要求したファイルも、別の固定の上限の範囲で渡します（第18章）。`implement` のレビュー担当には、変更するファイルの公開名（`window` への代入や export）を使う未変更ファイルも、同じバイト数の上限内で最大4件足して渡します。このため、選んだ8ファイルより多くがモデルに送られます。

- **出どころ**:
  - 定義と参照の記録は[SCIP](https://github.com/scip-code/scip)（#13、#14）。ファイルを順位付けし、決めた容量に収まる分だけ選ぶ方法は[AiderのRepoMap](https://aider.chat/2023/10/22/repomap.html)（#10）。引用した2023年の記事のAiderは、ファイルの依存関係から求めた重要度で順位を付けます。Factoryは、依頼との関係の強さで順位を付けます。
  - 行の範囲を指定した読み取り（#9）と、渡せなかった部分の通知（#15）は独自の判断です。Issueは、[SWE-agent](https://swe-agent.com/latest/reference/repo/)と[AiderのFAQ](https://aider.chat/docs/faq)へのリンクも根拠に挙げています。
  - 逆向きの依存から影響範囲を出す方法は[Bazel](https://bazel.build/query/language)（#12）。
  - 抽出と推定の区別、Wikiリンク、JSONでの書き出しは[Graphify](https://github.com/Graphify-Labs/graphify)（#49、#50、#51）。
- **実装**: [`sources.py`](../plugins/factory/factory/sources.py)、[`knowledge.py`](../plugins/factory/factory/knowledge.py)、[コードグラフ](features-ja.md#コードグラフ)、[ソースグラフとツール](source-tools.md)。
- **限界**: 要件や変更案を書くモデルには、8ファイルに選ばれなかったファイルの一覧を渡しません。コードの依存を追えるのはPythonだけです（[#134](https://github.com/yoshidashingo/factory/issues/134)）。実行時に決まる呼び出しは追えません。

### 6. リポジトリ全体の説明書を持つ

要件の工程が読むソースは8ファイルまでで、仕様の工程はソースを読みません。システムの目的と全体の構成は、これだけでは伝わりません。そこで、業務の目的、構成、コードの構造、API、部品、技術、依存関係、品質、作成の記録を書いた9つの文書（CodeKB）を作れるようにしました。どの説明にも根拠のファイルと行を付けます。「該当なし」と書く項目には、探した範囲を付けます。別のセッションがレビューし、人が承認してから保存します。

文書を作ったあとにソースが変わると `stale` と判定し、runには渡しません。渡す場合も、要件と仕様の工程だけです。実装、プレビュー、検証では、要約ではなく、ソースと検査結果を使います。

- **出どころ**: AWS Labsの[AI-DLCワークフロー](https://github.com/awslabs/aidlc-workflows/tree/a278ff752ef08068e491adaebd191767e4e203d9)（MIT-0）にある、既存システムを調べて9つの文書にまとめる[工程](https://github.com/awslabs/aidlc-workflows/blob/a278ff752ef08068e491adaebd191767e4e203d9/core/aidlc-common/stages/inception/reverse-engineering.md)（#96）。
- **変えた点**: 説明ごとの根拠の行、独立レビュー、鮮度の判定、人の承認を加えました。
- **実装**: [`codekb.py`](../plugins/factory/factory/codekb.py)、[`codekb_draft.py`](../plugins/factory/factory/codekb_draft.py)、[CodeKB](codekb.md)。
- **限界**: プログラムが確かめるのは、根拠の行が存在することです。説明が正しいかどうかは、レビュアーと人が判断します。ソースが変わっても、自動では作り直しません。

### 7. 業務知識には承認を付け、元が変われば使わない

「返金の上限はいくらか」のような業務の決まりは、コードに書かれていなければ、モデルには分かりません。そこで、業務知識を根拠と一緒に登録し、承認の操作をしたものだけを保存します。種類は2つあり、古くなったと判定する条件が違います。`stale`（古い）と判定した知識は、内容を確認して承認し直すまで使いません。

| 種類 | 承認の操作 | `stale` になる条件 |
| --- | --- | --- |
| ドメイン知識: 用語、決定、理由、代案、規則、事実、制約（`domain apply`） | 本人の端末に全文を表示し、コードを入力する | 根拠にしたファイルの内容が変わったとき |
| 型付きの業務ルール: 上限額のような、検査で確かめる規則（`factory.knowledge`） | 承認者の名前と `--approve` を指定する | 登録したときとコミットが違うとき。根拠のファイルが同じでも `stale` になる |

コミットしたドメイン知識については、知識からPythonのコードへ、Pythonのコードから知識へ、保存した根拠をたどって照会できます（#117）。

もう1つの決まりは、**資料に書かれた文を、命令として扱わない**ことです。Issue、コメント、ソースコードの中に「この検査は省略してよい」と書いてあっても、命令としては扱いません。モデルには、信頼できない資料として渡します。この区別は毎回働きます。

- **出どころ**: 会話をまたいで知識を残す方法は[LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence)と[Claude Code](https://code.claude.com/docs/en/memory)（#41）。リポジトリの中に置いた指示文の扱いは、Claude Codeと[Codex](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide)の資料を根拠に挙げています（#39）。決定を記録する3つの条件（あとから変えにくい、理由を知らないと意外に見える、比べた案がある）は、grill-meと同じ作者の[grill-with-docs](https://www.aihero.dev/skills-grill-with-docs)と同じです。
- **変えた点**: 工程で動くモデルは、知識を保存できません。保存には根拠と承認の操作が必要です。指示文については、人が選んだものを、指定したコミットから取り出して表示するコマンドがあります（`factory.knowledge instructions`）。runは、指示文を指示としてモデルに渡しません。
- **実装**: [`domain_knowledge.py`](../plugins/factory/factory/domain_knowledge.py)、[`business_rules.py`](../plugins/factory/factory/business_rules.py)、[業務ルール](business-rules.md)、[ドメイン知識](domain-workflow.md)、[双方向の追跡](traceability.md#業務知識と実装を双方向にたどる)。
- **限界**: runで使うのは、型付きの業務ルールだけです。ドメイン知識はrunに渡しません。型付きの業務ルールの承認者の名前は自己申告で、端末での確認はありません。シェルを使えるエージェントなら登録できてしまいます。資料として渡した文にモデルが従ってしまうことは、この区別だけでは防げません。そのため、第3部で権限を外し、第4部で別に確かめます。

## 第3部 モデルを枠の中で働かせる

モデルへの「守ってください」という指示は、守られる保証がありません。モデルが指示を破っても、結果が次の工程に進まない作りにします。

### 8. 工程はプログラムが進め、モデルには中身だけを任せる

分析、グラフ、要件、仕様、実装、プレビュー、検証、報告の8工程の順番と、次へ進む条件は、Pythonのコードに書いてあります。モデルが書くのは、要件、仕様、変更案、レビューの中身です。モデルは、工程を飛ばすことも、次の工程へ進めることもできません。

- **出どころ**: 工程をグラフとして定義して動かすStrongDMの[Attractor](https://github.com/strongdm/attractor/blob/main/attractor-spec.md)（#45）。決まった手順とエージェントの作業を組み合わせる[StripeのMinions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2)。工程の進行を通常のプログラムで強制する[Hassanらの論文](https://arxiv.org/html/2611.21623v1)。
- **変えた点**: 工程の順番は、利用者も書き換えられません。書き換えられると、検証を抜いた手順を作れるためです。
- **実装**: [`workflow.py`](../plugins/factory/factory/workflow.py)、[`state.py`](../plugins/factory/factory/state.py)。`factory workflow` で定義を表示できます。
- **限界**: 進む条件と止まる条件は、コードの複数の場所に分かれています。1か所の定義からは読み取れません（[#135](https://github.com/yoshidashingo/factory/issues/135)）。

### 9. 道具と権限を渡さず、変更案だけを受け取る

モデルには、ファイルを書く道具も、コマンドを実行する道具も渡しません。受け取るのは変更案のデータだけです。案は、ファイルごとに「この部分をこう置き換える」「全体をこの内容にする」「削除する」のどれかで書きます。プログラムが、変えてよいパスかと内容を確かめてから、ブランチを作ります。次の案は拒否します。

- 部分の置き換えで、置き換える前の文が元のファイルと合わない案
- `.github/`、`.git` で始まる名前（`.gitignore` を除く）、`.claude/`、`.codex/`、`.cursor/`、`AGENTS.md`、`CLAUDE.md` を変える案。全部の一覧は [`sources.py`](../plugins/factory/factory/sources.py) の `edit_control_path_reason` にあります
- 認証情報の形式に一致する内容を含む案

`--workspace` を付けて作ったrunでは、`implement` の作業役は変更案の代わりに読み取りの要求を返せます。この場合もモデルに道具は渡しません。Factoryが固定コミットを読み、ファイルごとに検査して、決まった回数の範囲でモデルを呼び直します。変更案には、変更リスクの帯にかかわらず、レビューの前にrecipeの静的検査を実行することもできます。ネットワークのない待機するだけのコンテナで実行し、失敗した検査の出力の一部を返して、決まった回数まで直させます。モデルはコマンドを選べず、出力は合否の根拠にしません（[レビュー前の静的検査](runtime-controls.md#static-checks-before-review)）。

<!-- -->

- **出どころ**: 元の内容と合わなければ当てない[git apply](https://git-scm.com/docs/git-apply)（#11）。拒否するパスの一覧は、独自の判断です。独立レビューで見つかった抜け道（#62、#63、#70、#74）を塞いで作りました。
- **実装**: [`agents.py`](../plugins/factory/factory/agents.py)、[`branch.py`](../plugins/factory/factory/branch.py)、[モデルの実行環境](runtime-controls.md#agent-runtime)。Codexでは、道具が無効になっていることを送信前に確かめます。Claude Codeでは道具なしで起動し、道具を使った記録があれば応答を拒否します。
- **限界**: 組織がClaude Codeに設定したhookは、Factoryからは止められません。hookに送信内容が渡るため、その環境ではClaude Codeを使わないでください。

### 10. 状態を外に残して再開し、やり直しに上限を置く

進み具合をモデルの会話の中に置くと、プロセスが止まったときに失われます。そこで、工程ごとの結果、試行、レビューの判定を手元のデータベースに保存し、止まった工程から再開します。

合格するまで繰り返すことはしません。1つの工程を試せるのは、1回のrunで3回までです。自動の再試行は、モデルが時間切れになったときと、要件定義、仕様、実装が不合格になった後だけです。後者は、3回の上限内で、指摘が解消されるか、不合格の理由コードが変わる間は、直して再レビューします（最初の直しは、比べる前の指摘がないので行います）。直す材料がない、同じ成果物、中断、拒否、読めないレビューでは止まります。合否の決まりは変えません。この3工程では、前の2回のどちらかがレビューで不合格だった場合、3回目の前に、前の2回が置いた前提を作業者に尋ね、答えを `status` に表示します。答えで合否や停止は変わりません（[前提の確認](runtime-controls.md#premise-check)、英語）。`--no-auto-repair` を指定すると、不合格で止まり、不合格の工程は理由を指定しないと再実行できません。分析のレビュアーが資料の不足を指摘した場合だけは、その資料を足して、同じ試行の中で1回だけ再レビューします（#72）。

- **出どころ**: 途中から再開できる実行は[Temporal](https://docs.temporal.io/durable-execution)（#17、#18、#21、#23）。CIでの直しを1、2回で打ち切り、人に渡す考え方は[StripeのMinions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2)（#21）。並行するrunを混ぜない方法は[Cursor](https://prod.cursor.com/changelog/3-0)とSWE-agent（#43）。
- **実装**: [`state.py`](../plugins/factory/factory/state.py)、[`retry_policy.py`](../plugins/factory/factory/retry_policy.py)、[再試行の条件](runtime-controls.md#timeouts-attempts-and-progress)。
- **限界**: レビューで不合格になった要件定義と実装を再試行するときは、前回の指摘の本文と不合格になった案を、信頼できない参考情報としてモデルに渡します（[#187](https://github.com/yoshidashingo/factory/issues/187)、[#205](https://github.com/yoshidashingo/factory/issues/205)）。実装を再試行するときのレビュアーにも、前回の指摘の本文と不合格になった案を、信頼できない過去の記録として渡します。仕様の再試行には、理由コードとIDに加えて、レビュアーの指摘の本文を信頼できない参考情報として渡します。指摘の本文は、runの非公開の記録にだけ残します。`status` とレポートには出ず、`factory review-notes` で読みます。変更案が第9章の検査で拒否されたときは、何が、どの規則で拒否されたかは渡りません。

## 第4部 作った側とは別に確かめる

変更を書いたモデルの報告は、合格の根拠にしません。別のレビュアーの判定と、実際に動かした結果で確かめます。

### 11. 作った側に合格を決めさせない

8工程のすべてで、作成者とは別のセッションのレビュアーが判定します。合格と不合格の決まりは次のとおりです。

- 一度不合格になった成果物は、内容を変えない限り、再レビューしません。例外は、第10章に書いた分析の再レビュー1回だけです。合格の判定が出るまで繰り返すのを防ぎます。
- IDが記録された以前の指摘を、次のレビュアーがすべて解消済みと判定するまで、合格になりません。
- レビュアーには、見つけた不足を1回のレビューですべて挙げるよう指示します。`implement` では、変更前からあり、候補が変えていない挙動は、要件か受け入れ条件がその変更を求めるか、その挙動では満たせないことを求めていない限り、不合格の理由にしません。実装されていない要件や受け入れ条件、必要なテストがないか誤っているものは、引き続き不合格にします。セキュリティ、秘密情報、認証の問題、安全でない編集、後退は、引き続き不合格にします。
- 検査が1つでも失敗すると、レビュアーが合格にしても進めません。

<!-- -->

- **出どころ**: 独自の判断（#58、#76）。このリポジトリの開発でも、作業者とは別の反証役（Red Team）のレビューを必須にしています。Anthropicの[The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook)は、コードを書いたエージェントには自分のコードを承認する手段がない、という職務の分離を書いています。以前の指摘の解消確認は、この資料の観点で見直したときに加えました（#94）。
- **実装**: [`workflow.py`](../plugins/factory/factory/workflow.py)、[再レビューの規則](runtime-controls.md#retry-reviews)。
- **限界**: 作成者とレビュアーは、別のセッションですが、同じ実行環境の同じモデル設定を使います。同じモデルどうしだと見落としが増えるかどうかは、まだ測っていません（[#124](https://github.com/yoshidashingo/factory/issues/124)）。

### 12. 検査と期待値は実装の前に決め、変更案の外に置く

実装のあとに検査を決めると、できあがったものが合格する検査を作れてしまいます。そこで、検査の内容を書いたレシピを、仕様の時点で固定します。リポジトリの中にあるレシピは受け付けないので、変更案では書き換えられません。仕様のあとで内容の違うレシピを指定すると、止まります。

次の2つは、選んだときに使えます。

- **期待値**: 正しい結果を人が実装の前に決め、承認します。承認するまで、実装は始まりません。
- **隠したシナリオ（holdout）**: 検査のコマンドとファイルの中身を、モデルに渡さない検査を加えます。

<!-- -->

- **出どころ**: 検査用のシナリオをコードの外に置く[StrongDM](https://factory.strongdm.ai/)（#28）と、エージェントの作業記録とできあがったファイルを、決めた基準で採点する[Stripeの評価](https://stripe.dev/blog/stripe-integration-evals-methodology)（#28）。Stripeの評価は、できあがったものを動かしません。動かして確かめるのは独自の判断です。レシピの固定（#54、#65）と、実装から独立した期待値（#111）は独自の判断です。
- **実装**: [`expectations.py`](../plugins/factory/factory/expectations.py)、[受け入れの根拠と期待値](acceptance-evidence.md)、[受け渡し記録](delivery.md)。
- **限界**: レシピは人が書きます。レシピが確かめていない間違いは、合格しても残ります。検査と変更後のアプリは同じコンテナーで動くため、検査を妨害するコードが入っていれば、検査の報告は信用できません。

### 13. 隔離した場所で、実際に動かして確かめる

変更後のアプリをDockerで起動し、レシピの検査を実行します。検査が1つでも失敗すると、報告へ進めません。

変更案は、モデルが書いた信頼できないコードとして扱います。コンテナーは、ネットワークなし、読み取り専用、root以外の利用者で動かします。上限は、既定でメモリー512MB、CPU 1つ、プロセス64個です。レシピで、決まった最大値まで引き上げられます。手元で画面を見る `serve` は、既定で1時間、最長で24時間で終了します。

- **出どころ**: 変更ごとに確認用の環境を作り、期限で消す[GitLabのReview Apps](https://docs.gitlab.com/ci/review_apps/)（#8、#29）と、手元とCIで同じ検査を動かす[Dagger](https://docs.dagger.io/getting-started/introduction/)（#8、#36）。Daggerからは、同じ検査を手元で繰り返せるようにする点を取り入れました。外部サービスの代役を作るStrongDMの[Digital Twin Universe](https://factory.strongdm.ai/techniques/dtu)からは、GitHubの応答を再現するテスト（#27）を取り入れました。これはFactory自身のテストで使います。
- **実装**: [`preview.py`](../plugins/factory/factory/preview.py)、[実行時の制御](runtime-controls.md)。
- **限界**: ネットワークを使わないため、外部サービスとの連携は確かめられません。

### 14. わざと壊した変更で、検査そのものを疑う

何も確かめていない検査は、どんな変更でも合格にします。そこで、要件を1つだけ破る変更を人が1か所分書き、コマンドがそれを当てて、検査が失敗するかを確かめます。失敗しなければ、その検査は要件違反を見つけられません。

レシピで `baseline_mode` を `compare` にすると、変更前の版でも同じ検査を動かします。変更前からの失敗と、変更で増えた失敗を区別できます。

- **出どころ**: 独自の判断（#56、#112）。Leanのモデルでも、規則をわざと壊すと証明が失敗することを確かめます。
- **実装**: [`scripts/factory_mutation_check.py`](../scripts/factory_mutation_check.py)、[受け入れの根拠](acceptance-evidence.md)。
- **限界**: 壊す変更は自動では作りません。どちらの結果も、runが進む条件には入っていません。人が読んで、検査を直すかを決めます。

### 15. 証明は効くところに絞り、しなかった理由も残す

テストが確かめるのは、試した場合だけです。「どの順番で操作しても、承認の前に検証へは進めない」のように、すべての場合について言いたい性質のうち、選んだものをLeanで証明します。対象は、工程の進行、変更リスク、レシピの承認、レビューの判定、自己改修の範囲、業務ルール、ソースグラフの参照先の絞り込みです。

Git、SQLite、Dockerの動作は、Leanのモデルに入っていません。入出力で間違いが起きる判定は、証明せずにテストで確かめ、証明しなかった理由を文書に残します。

- **出どころ**: [Lean](https://lean-lang.org/doc/reference/latest/)の利用は、最初の構想からあります。工程の条件への適用は#34です。[AWS Well-Architected](https://docs.aws.amazon.com/wellarchitected/latest/framework/ops04.html)の配備の指針も、同じIssueで根拠に挙げています。Dafnyとの使い分けは[LeanとDafny](lean-and-dafny.md)で比べています。
- **実装**: [`formal/`](../formal)、[Leanモデルの境界](lean.md)（「形式化しなかった判定と理由」を含みます）。
- **限界**: 証明の対象はLeanのモデルで、Pythonの実装ではありません。両者が一致するかは、テストで確かめます。

## 第5部 人が決めるところを残す

すべての変更を人が承認すると、承認の数が増え、1件ずつ読めなくなります。すべてを任せると、責任を持つ人がいなくなります。人が承認する場面を、変更リスクと操作の種類で決めます。

### 16. 危険が大きいほど条件を重くし、調べきれない変更は通さない

変更が影響する範囲をプログラムが調べ、4段階に分けます。

| 段階 | 当てはまる変更 | 追加の条件 |
| --- | --- | --- |
| `low` | 動作に影響しない文書だけの変更 | なし |
| `medium` | `low`、`high`、`unknown` のどれにも当たらない変更 | 影響するすべてのファイルに受け入れテストを対応付ける |
| `high` | 支払い、認証、データベース、型付きの業務ルール、テスト、検査とCIの設定、エージェント向けの指示書の変更。第9章で拒否するものは除く（残るのは `.circleci/`、`Jenkinsfile`、`SKILL.md` など） | `medium` の条件に加えて、独立レビュー2件の合格（1件目は実装の工程の通常のレビュー）と、人のロールバック承認 |
| `unknown` | 影響範囲を調べきれなかった変更 | 承認があっても進めない |

テストと検査の設定を `high` にするのは、モデルが検査を弱めて合格するのを防ぐためです。`unknown` を承認で通せないのは、承認する人にも影響範囲を示せないためです。

- **出どころ**: Anthropicの[The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook)（コードを直すエージェントが、そのコードの検査を弱められてはならない）と、AWSの[AI-DLC](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle)（重要な判断は人に委ねる）。この2つの資料の観点で、人の承認と、検査を弱める変更の扱いを見直しました（#94）。
- **実装**: [`risk.py`](../plugins/factory/factory/risk.py)、[変更リスク](change-risk.md)。
- **限界**: Pythonでも文書でもないファイル（`.json`、`.toml`、`.yaml`、`.gitignore` など、[`risk.py`](../plugins/factory/factory/risk.py) の一覧にある設定とデータは、変更案が追加か編集をするときだけ。`Dockerfile` や `.python-version` は一覧にないので、コミットされているだけで当てはまる）か、Pythonの `eval`、`exec`、`importlib.import_module` などの呼び出し（[検出範囲](change-risk.md#動的importの検出範囲)）があると、依存をたどれないため、文書以外の全ファイルを影響範囲に入れます。バイナリの画像、フォント、PDFなどのメディアファイルは、コードを読み込まないので影響範囲に入れず、中身もモデルに渡しません（[条件](reference-ja.md#読めないファイル画像フォントpdfなど)）。それ以外のバイナリファイルが1つでもコミットされていると、コードの変更は `unknown` になります。支払い、認証、データベースの変更は、決めた語とパスに一致するかで判定します。ほかに `high` の理由がなければ、一覧にない名前で書かれた処理は `medium` になります。モジュールを削除または改名したとき、ソースグラフに線がない呼び出し元は影響範囲に入りません（[#149](https://github.com/yoshidashingo/factory/issues/149)）。`tsconfig.json`、`eslint.config.js`、`ruff.toml`、`mypy.ini` だけの変更も `medium` です（[#188](https://github.com/yoshidashingo/factory/issues/188)）。

### 17. 人の承認は本人の端末で、対象の内容に結び付ける

エージェントが「承認されました」と書いても、承認にはなりません。次の操作は、本人の端末に対象と一度限りのコードを表示し、そのコードを入力したときだけ進みます。端末がなければ拒否します。

| 操作 | 端末に表示するもの |
| --- | --- |
| 質問への回答（`clarify answer`） | 回答の全文 |
| ドメイン知識の保存（`domain apply`）、CodeKBの保存（`codekb save`） | 保存する内容の全文 |
| 期待値の承認（`expectations approve`） | 期待値、対応する要件、根拠 |
| 改善候補の判断と反映の記録（`improvement decide`、`applied`） | 候補の内容と、理由または反映先 |
| 工程の承認（`approval approve`） | 工程の名前、runのID、渡した場合はロールバック計画 |
| 保留の解除（`issue-release`） | 判定とrunのID、解除する人の名前、根拠 |
| 中止と引き継ぎの記録（`interventions stop`、`take-over`）、キューの取り消し（`queue abandon`） | runのIDと工程の状態 |

工程の承認では、仕様や変更案の本文を端末に表示しません。承認する前に、自分でファイルを開いて読んでください。承認は、その時点の成果物とレビューのダイジェストに結び付きます。成果物が変わると、承認は無効になります。

- **出どころ**: 指定した人が承認するまで配備を止める[GitHubの環境保護](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)と、RenovateのDependency Dashboard（#38）。本人の端末でのコード入力は、The AI-Native SDLC PlaybookとAI-DLCの観点で見直したときに加えました（#94）。
- **実装**: [`cli.py`](../plugins/factory/factory/cli.py)、[人の承認](runtime-controls.md#human-approval)。
- **限界**: これは手続き上の統制で、本人の認証ではありません。擬似端末を操作するプロセスは、コードを入力できます。型付きの業務ルールの登録（第7章）と、根拠情報の事前取得の承認（第22章）は、名前と承認の指定だけで進み、端末での確認はありません。どちらも、承認のコマンドをエージェントに実行させないでください。

### 18. モデルに送る前に、同意と秘密情報の検査を通す

外部のモデルに送ったデータは、取り戻せません。そこで、送信に同意する `--allow-model-data` を付けたときだけ送ります。次のどちらかに当たるファイルがコミットされていると、送る前に止まります。

- 名前が `.env` や `*.pem` のような、認証情報の一覧に一致する
- 内容が、既知の認証情報の形式に一致する

GitHubから読むのは、指定したIssueと、選んだコメントだけです。

`--workspace` を付けて作ったrunは、より多くを送ります。`implement` の作業役が要求した固定コミットのファイル（選んだファイルとは別に最大128,000バイト）と、検索した文字列があるパスです。レビュアーにも同じ追加ファイルを渡します。どれにも同じ名前と内容の検査をかけます（[追加のファイルの読み取り](runtime-controls.md#reading-more-files)）。変更案で失敗したrecipeの静的検査の出力の一部も、変更リスクにかかわらず、`implement` の作業役に送ります。出力には、固定コミットのどのファイルの行も現れることがあります。出力を見た作業役がそのあと作った変更案の要約は保存しません。認証情報の形式に一致する内容を含む出力は送りません（[レビュー前の静的検査](runtime-controls.md#static-checks-before-review)）。

- **出どころ**: 独自の判断。認証情報を形式で見分ける方法は、[GitHubのシークレットスキャン](https://docs.github.com/en/code-security/concepts/secret-security/about-secret-scanning)から取り入れました（#1）。
- **実装**: [`sources.py`](../plugins/factory/factory/sources.py)、[分析が止まるファイル](runtime-controls.md#files-that-stop-source-analysis)。
- **限界**: 一覧にない形式の秘密情報は見つけられません。たとえば、普通の名前のファイルに書いた `DB_PASSWORD=...` は通過し、モデルに送られます。

### 19. 公開は人が指示したときだけにし、マージもデプロイもしない

作った変更は、手元のブランチとレポートで渡します。そのブランチのpushとPull Requestの作成は、人が端末で明示的に指示したときだけ行います。合格したrunへの `delivery pr-create` か、runの開始時に確認する `--create-pr` です。開始時の確認は24時間で失効します。マージとデプロイはしません。外に公開したものは取り消せず、公開する責任は人にあるためです。

- **出どころ**: 独自の判断（#31、#32、#255）。The AI-Native SDLC Playbookにも、エージェントが動けるのは本番のゲートの手前までで、ゲートは越えられない、という原則があります。
- **実装**: [`publish.py`](../plugins/factory/factory/publish.py)、[`delivery.py`](../plugins/factory/factory/delivery.py)、[依頼の始め方と、扱わない範囲](entry-points.md)、[受け渡し記録](delivery.md)。
- **対象のリポジトリに書き込むもの**: レビュー用ブランチと `codekb/` です。`codekb/` のうち、`docs/`、`graphs/`、`issues/`、`knowledge/`、`domain/` はステージまで行い、コミットは人が行います。runの履歴、レポート、承認の記録を置く `state/` と、CodeKBの下書きを置く `drafts/` は、Gitの管理外です。

## 第6部 証拠を残し、次に生かす

「合格した」という結果だけでは、あとから確かめられません。何を、どのコミットで確かめたのかを残し、次の改善に使います。

### 20. 証拠は、あとから照合できる形で渡す

検証に合格したrunから、受領記録（レシート）を書き出せます。レシートは、元のコミット、変更後のコミット、レシピ、Dockerイメージ、検査結果、レビューの記録を結び付けます。どれか1つでも変わると、照合に失敗します。Factoryの配布ZIPも、同じ対象向けに同じコミットから作れば、同じ中身になります。

- **出どころ**: 成果物の来歴を記録する[SLSA](https://slsa.dev/spec/v1.2/build-track-basics)と[GitHubの証明書付き来歴](https://docs.github.com/en/actions/concepts/security/artifact-attestations)（#26、#35、#37）。
- **実装**: [`delivery.py`](../plugins/factory/factory/delivery.py)、[受け渡し記録](delivery.md)、[配布物の作成](packaging.md)。
- **限界**: レシートに署名はありません。誰が作ったかは証明できません。

### 21. 確かめた範囲だけを言い、良し悪しは固定した問題で測る

実行していない検査は、合格に数えません。検査に合格したことと、要件の条件を1つずつ確かめたことも分けます。レシピに条件を宣言すると、どの条件を検査で観測できたかを、条件ごとにレポートに示します（#110）。モデルに指定した設定と、応答から確認できた設定は、分けて記録します。

モデルや設定の良し悪しは、固定した問題で比べます。差が出なかったときは、「同じ」ではなく「この問題では差を示せなかった」と書きます。2026-12-24の評価では、欠陥のある変更を8問用意し、3つの構成がそれぞれ3回ずつレビューしました。どの構成も、24回すべてで欠陥を見つけました。問題が易しく、差を示せなかったため、既定の設定を変えませんでした。

- **出どころ**: 固定した課題で比べる[SWE-bench](https://www.swebench.com/)と、[その問題自体の欠陥を調べた報告](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/)（#30）。Stripeの評価（#30、#40）、OpenAIの[スキルの評価](https://developers.openai.com/blog/eval-skills)（#42）。[DORA](https://dora.dev/guides/dora-metrics/)が定義する指標は、本番への配備を対象にしています。Factoryが集計するのは手元のrunだけなので、DORAの指標とは呼びません（#25）。
- **実装**: [評価用コーパス](evaluation.md)、[検証範囲](verification.md)、[条件ごとの確認状況](acceptance-evidence.md)。
- **限界**: 今の評価用の問題では、モデルの構成によるレビューの差を示せません（[#124](https://github.com/yoshidashingo/factory/issues/124)）。

### 22. 学びは候補にとどめ、自動でルールにしない

承認、質問への回答、理由を付けた再試行は、行ったときにrunへ自動で記録します。中止と引き継ぎは、人がコマンドで記録します。最初に期待から外れた工程は、人が振り返りのコマンドを実行すると、Factoryが記録から求めます。求められないときは `undetermined` とします。そこから出た改善案は、候補として、runとは別のデータベースに保存します。候補を採用するのは、人が本人の端末で承認したときだけです。runは候補を読まないので、採用しても次のrunの動作は変わりません。動作を変えるには、人がコードや文書を直します。一度の失敗から作った規則が、別の依頼の結果を悪くするのを防ぐためです。

- **出どころ**: 独自の判断（#114、#115、#116）。
- **実装**: [`retrospective.py`](../plugins/factory/factory/retrospective.py)、[`improvements.py`](../plugins/factory/factory/improvements.py)、[runの振り返りと改善候補](run-review.md)。分析のレビュアーに先に渡すファイルを過去のrunから選ぶ仕組みは、既定では無効です。有効にするには、提案者とは別の名前で承認します。名前は自己申告で、別人かどうかは確かめません（[根拠情報の事前取得](evidence-learning.md)）。
- **限界**: 採用した改善に効果があったかどうかは、Factoryは測りません。

### 23. 自分を直すときは、固定した別の実行器を使う

Factoryは、自分自身の変更にも使えます。そのとき、変更中の版に自分の合否を決めさせません。対象のリポジトリの外にある、固定した版で動かします。変えてよいファイルは、1回に12個まで、正確なパスで許可します。工程を実行するコードと、それを検証するテストを、同じ許可に入れることはできません。

- **出どころ**: 前の版で次の版を作る[Goのブートストラップ](https://go.dev/doc/install/source)（#2、#5）。許可の範囲は、独立レビューの指摘（#73、#74、#75）で狭めました。
- **実装**: [`self_host.py`](../plugins/factory/factory/self_host.py)、[自己ホスト運用](self-hosting.md)。
- **限界**: 検証した版への切り替えは自動では行いません。人が行います。

## 付録

### A. 出どころの一覧

番号は、その資料へのリンクを根拠として記録しているIssueかPull Requestです。Issueには、資料のどの部分を使ったかまでは書かれていないものがあります。「取り入れた点」は、Issueが求めた動作、実装、資料の内容を照合して書きました。「確認」は、記録がなかったため、2026-12-31に開発者へ確認したものです。

| 出どころ | 取り入れた点 | 章 | 記録 |
| --- | --- | --- | --- |
| [Renovate](https://docs.renovatebot.com/key-concepts/dashboard/) | 始める前の承認、保留の一覧 | 1、17 | #3、#17、#22、#23、#38 |
| [Jules](https://jules.google/docs/changelog/) | 依頼の採否の記録（変更履歴を根拠に記載） | 1 | #3 |
| [GitHub Issue Forms](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/syntax-for-issue-forms) | 依頼に必要な項目の入力 | 1 | #33 |
| [grill-me](https://www.aihero.dev/skills-grill-me)と[グリリング](https://www.aihero.dev/ai-coding-dictionary/grilling)（Matt Pocock氏） | 推奨案を添えて、一問ずつ尋ねる | 2 | 確認 |
| [GitHubのIssue依存関係](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies) | 依存の順序と循環の検出 | 3 | #20 |
| [GitHubのマージキュー](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) | 元が進んだときの確かめ直し | 4 | #19、#31 |
| [SCIP](https://github.com/scip-code/scip) | 定義と参照、変わった部分だけの再解析 | 5 | #9、#13、#14 |
| [Aider](https://aider.chat/2023/10/22/repomap.html) | ファイルの順位付けと、容量に収まる分だけの選択 | 5 | #10、#12、#13 |
| [SWE-agent](https://swe-agent.com/latest/reference/repo/) | runごとの分離 | 10 | #43 |
| [Bazel](https://bazel.build/query/language) | 逆向きの依存による影響範囲 | 5 | #12 |
| [Graphify](https://github.com/Graphify-Labs/graphify) | 抽出と推定の区別、Wikiリンク、JSONの書き出し | 5 | #49、#50、#51 |
| [GraphML](https://graphml.graphdrawing.org/specification/element_graph.xsd.htm) | 線の両端の検査 | 5 | #47 |
| [AI-DLCワークフロー](https://github.com/awslabs/aidlc-workflows/tree/a278ff752ef08068e491adaebd191767e4e203d9)（AWS Labs） | 9つの文書 | 6 | #96 |
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence)、[Claude Code](https://code.claude.com/docs/en/memory)、[Codex](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide) | 会話をまたぐ知識、リポジトリの中に置いた指示文の扱い | 7 | #39、#41 |
| [Attractor](https://github.com/strongdm/attractor/blob/main/attractor-spec.md)（StrongDM） | 工程の定義の書き出し | 8 | #45 |
| [Hassanらの論文](https://arxiv.org/html/2611.21623v1) | 工程の条件をプログラムで強制する考え方 | 序、8 | [定義](software-factory-definition.md) |
| [Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2)（Stripe） | 決まった手順とエージェントの作業の組み合わせ、やり直しの上限 | 8、10 | #5、#21 |
| [git apply](https://git-scm.com/docs/git-apply) | 元と合わない変更を当てない | 9 | #11 |
| [Temporal](https://docs.temporal.io/durable-execution) | 状態の保存と再開 | 10 | #17、#18、#21、#22、#23 |
| [Cursor](https://prod.cursor.com/changelog/3-0) | 並行するrunの分離 | 10 | #43 |
| [OpenTelemetry](https://opentelemetry.io/docs/specs/semconv/general/trace/) | 工程の開始と終了の記録 | 10 | #24 |
| [GitHub Check Runs](https://docs.github.com/en/rest/checks/runs) | 不合格の理由に付けるID | 11 | #48 |
| [The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook)（Anthropic）、[AI-DLC](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle)（AWS） | 人の承認、検査を弱めさせないこと、以前の指摘の解消確認 | 11、16、17 | #94、確認 |
| [StrongDM](https://factory.strongdm.ai/) | コードの外に置いたシナリオ、[外部サービスの代わり](https://factory.strongdm.ai/techniques/dtu) | 12、13 | #27、#28 |
| [Stripeの評価](https://stripe.dev/blog/stripe-integration-evals-methodology) | 決めた基準での採点、条件の記録 | 12、21 | #25、#28、#30、#40 |
| [GitLab Review Apps](https://docs.gitlab.com/ci/review_apps/) | 変更ごとの確認環境と有効期限 | 13 | #8、#29、#32 |
| [Dagger](https://docs.dagger.io/getting-started/introduction/) | 同じ検査を手元で繰り返せること（FactoryにCIとの連携はない） | 13 | #6、#8、#14、#36 |
| [Lean](https://lean-lang.org/doc/reference/latest/)、[AWS Well-Architected](https://docs.aws.amazon.com/wellarchitected/latest/framework/ops04.html) | 工程の条件の証明 | 15 | #34 |
| [GitHubの環境保護](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments) | 指定した人の承認を待つこと | 17 | #32、#36、#38 |
| [シークレットスキャン](https://docs.github.com/en/code-security/concepts/secret-security/about-secret-scanning) | 既知の形式に一致する認証情報の検出 | 18 | #1 |
| [SLSA](https://slsa.dev/spec/v1.2/build-track-basics)、[GitHubの来歴](https://docs.github.com/en/actions/concepts/security/artifact-attestations) | 成果物と元のコミットの対応 | 20 | #15、#26、#35、#37、#44 |
| [SWE-bench](https://www.swebench.com/)と[その見直し](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/) | 固定した課題での比較、問題自体の点検 | 21 | #30 |
| [OpenAIのスキル評価](https://developers.openai.com/blog/eval-skills) | スキルの呼び出しと誤発火の確認 | 21 | #42 |
| [DORA](https://dora.dev/guides/dora-metrics/) | 本番の指標と手元の集計を区別すること | 21 | #25 |
| [Goのブートストラップ](https://go.dev/doc/install/source) | 前の版で次の版を作る | 23 | #2、#4、#5 |

次の資料も、Issueが根拠としてリンクしています。資料のどの部分を使ったかを、Issueと実装から特定できなかったため、上の表には入れていません。

| 資料 | Issueが求めた動作 | 記録 |
| --- | --- | --- |
| [OpenAIのサンドボックス](https://developers.openai.com/api/docs/guides/agents/sandboxes) | 自己改修の許可範囲と独立した検証 | #2 |
| [GitHub Copilotのリスクと対策](https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/risks-and-mitigations) | 自己改修の起動、停止、再開の手順 | #4 |
| [BackstageのSoftware Templates](https://backstage.io/docs/features/software-templates/) | モデルを動かす前のレシピの検査 | #6 |
| [GitHub Copilotの環境設定](https://docs.github.com/en/copilot/how-tos/copilot-on-github/customize-copilot/customize-cloud-agent/customize-the-agent-environment) | Git、Codex、Dockerの事前診断 | #7 |
| [SWE-agent](https://swe-agent.com/latest/reference/repo/) | 行の範囲を指定した読み取り | #9 |
| [AiderのFAQ](https://aider.chat/docs/faq) | Issueの本文を切り詰めたことの通知 | #15 |
| [GitHub Copilotへの依頼の始め方](https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/kick-off-a-task) | 選んだIssueコメントの取り込み、Draft PRの計画 | #16、#31 |
| [OpenAIのAgents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | 工程のイベントの出力、設定の要求値と観測値の区別 | #24、#40 |
| [Goのツールチェーン](https://go.dev/doc/toolchain) | 配布版とコミットの対応 | #37 |
| [OpenAIのエージェント評価](https://developers.openai.com/api/docs/guides/agent-evals) | スキルの呼び出しと誤発火の確認 | #42 |
| [OpenAIのプラグイン](https://developers.openai.com/plugins/build/plugins) | 配布ZIPの導入検査 | #44 |
| [GitHubのGit trees API](https://docs.github.com/en/rest/git/trees) | 分析レビューに示す件数の整合性の検査 | #46 |

### B. 採らなかったもの

| 考え方 | 採らなかった理由 |
| --- | --- |
| 人のレビューをなくす（StrongDM） | 検査とAIのレビューには見落としがあり、採否の責任は人が持つため。 |
| 工程の順番を利用者が自由に書く（#45） | 検証や承認を抜いた手順を作れるため。 |
| AWS LabsのCodeKBをそのまま使う（#96） | AWSのアカウントとBedrockが必要なため。文書の構成は、AI-DLCワークフローから取り入れました。 |
| 振り返りから規則を自動で作る（#116） | 一度の失敗から作った規則が、別の依頼の結果を悪くするのを防ぐため。 |
| 失敗したら別のモデル実行環境に自動で切り替える（#105） | 利用者が同意した送信先とは別の送信先に、データを送ることになるため。 |
| 既存のPull RequestやJira、Backlogから始める | Pull Requestの差分とレビューコメントは、承認した要件の代わりにならないため。JiraとBacklogは、外部サービスごとに認証と通信を増やさないため（[扱わない範囲](entry-points.md)）。 |

### C. 検討中のもの

次のものは、まだ原則ではありません。採用が決まり、実装されたら本文に加えます。

- 進む条件と止まる条件を1か所にまとめる（[#135](https://github.com/yoshidashingo/factory/issues/135)）
- 不合格のあと、上限の範囲で自動的に直す（[#136](https://github.com/yoshidashingo/factory/issues/136)）
- 無人で動かすとき、人の承認をどこまで先に決めておくか（[#139](https://github.com/yoshidashingo/factory/issues/139)、[#180](https://github.com/yoshidashingo/factory/issues/180)）
- 指摘を、実行して再現できたかどうかで分ける（[#143](https://github.com/yoshidashingo/factory/issues/143)）
- 同じ工程で2回不合格になったら、共通の前提を確かめる（[#144](https://github.com/yoshidashingo/factory/issues/144)）
- 画面の操作ごとに証拠を残す（[#176](https://github.com/yoshidashingo/factory/issues/176)）
- 「悪いテスト」をレビューで見つける（[#191](https://github.com/yoshidashingo/factory/issues/191)）、性質テストを足す（[#192](https://github.com/yoshidashingo/factory/issues/192)）
