# 変更リスクの扱い

`implement`中にFactoryは、固定したbase commitとレビュー済みgraphに変更候補を重ねてリスクを判定します。
Pythonだけで静的importを使うプロジェクトでは、base側と候補側の両方の依存関係をたどります。
base側の`import`は、レビュー済みgraphの辺に加えて固定した内容からも読み直すため、graphに辺がなくても、削除や改名をするモジュールの呼び出し元を影響範囲に含めます。
抜粋が途中で切れているPythonファイルは全文を読み直します。以前の版が作ったrunのgraphや、`import`の件数やサイズの上限で辺がない場合も同じです。
この読み直しは依存を足すだけで、次のように広めに解決します。候補側の解決は変わりません。

- 同じモジュール名のファイルが複数ある場合（例: `a.py`と`src/a.py`）は、すべてを依存先とみなします。
- `import`するファイルより上のディレクトリは、どれもimportの起点とみなします（例: `scripts/`内の隣のファイル、`services/api/`を起点にした`app.util`）。
- `a.b.c`の`import`は、親パッケージ`a`と`a.b`にも依存するとみなします。
- 相対`import`のパッケージ名が決まらない場合は、書かれた名前をそのままモジュール名とみなします。

`import`するファイルより上にないディレクトリを`sys.path`へ足すコードの依存は、静的には分からないため影響範囲に入りません。
広く解決した分だけ影響範囲が増え、512ファイルの上限を超えると`unknown`になります。読み直した依存が辺の上限（50,000）を超えた場合も`unknown`です。
ほかの言語のソースやPythonの動的importを検出した場合は依存を正確にたどれないため、固定済み解析に含まれる文書以外の全ファイルを影響範囲に含めます。
変更数や影響範囲が上限を超える場合、または解析から除外された実行候補がある場合は`unknown`となり、previewに進めません。
画像、フォント、PDFなどのバイナリのメディアファイルは、変更しない限り実行候補に数えません（[条件](reference-ja.md#読めないファイル画像フォントpdfなど)）。

この判定は決定的なヒューリスティックで、ソースを実行しません。
リスクの確率や完全なセキュリティ評価を示すものではなく、このrunで確認できた範囲をまとめます。
影響範囲に含まれるソースの解析抜粋が途中で切れている場合、Factoryは固定したrevisionから全文を読み直して高リスクの兆候を判定します。
ファイル数または合計サイズの上限内で全文を読めない場合は、`unknown`で停止します。

## リスク帯と追加条件

| 帯 | 意味 | 追加条件 |
| --- | --- | --- |
| `low` | 動作に影響しない文書だけの変更 | リスク専用の承認は不要。既存のstage gateは続く |
| `medium` | 実行対象を含み、上限内の調査で未解決の欠落や高リスクの兆候が見つからない | 影響する全ファイルに対応付けた受け入れ確認が必要 |
| `high` | 支払い、認証、DBに関する兆候、型付き業務ルール、または検証を左右するファイル・CI設定・エージェント向け指示書の変更などを検出 | 影響範囲のcheck、`implement`の通常reviewを1件目に含む独立review合計2件のPASS、運用者のrollback承認がpreview前に必要 |
| `unknown` | 調査上限を超えた、またはgraphや解析範囲の欠落が残る | `high`と同じreview・rollback承認が必要。欠落は承認で免除できず、解消するまでpreviewできない |

高リスクの兆候は、識別子（`is_authenticated`、`jwt`、`permission`、`api_key`など）、SQL文（`DELETE FROM`、`drop table`、`cursor.execute(`など）、パスの語（`migrations/`など）、日本語の語（`権限`、`支払`など）で検出します。
小文字の`select 列 from 表`は通常の英文と区別できないため、`select * from`以外は検出しません。
語の一致による検出なので、別の名前で書かれた認証・支払い・DB処理は見落とす可能性があり、`medium`は安全を意味しません。
`role`、`cookie`、`price`、`transaction`のように通常の変更にも多い語と、暗号化、動的な評価は対象外です。

risk reportの`schema_version`は、保存済みreportの帯が上がり得る規則変更のたびに上げます。変更パスだけで該当reportを見分けられる規則は、版を上げずに該当reportだけを無効にします。
現在は`4`です。版`3`では抜粋より後の`import`、構文解析の上限、大文字を含む拡張子の扱いを、版`4`ではbase側の`import`の読み直しを変え、影響範囲が広がる、`medium`が`high`になる、または未解決になる場合があるためです。
`1`、`2`、`3`の`medium`と`high`は旧規則で判定されているため無効とし、previewへ進めません。版`3`は、Pythonファイルを変えないreportでも、解析上限を超える未変更のPythonファイルを起点に影響範囲が広がることがあります。`high`はrollback承認済みでも同じです。新しいrunで判定し直してください。
`low`（文書だけの変更）はこれらの規則で変わらないため読めます。`unknown`はもともと停止します。
verifyまで完了したrunも対象です。無効なreportを持つrunからは、receiptとdraft PR計画を新しく作れません。発行済みのreceiptも、改ざんとは別のエラー（旧規則で判定）として検証に失敗します。
`status`の`change_risk.status`は`invalid`になります。

判定上限は変更12ファイル、影響512ファイル、追加調査64ファイル、合計16 MiBです。

テストやcheckの結果を左右するファイルの変更は`verification_control_signal`として`high`に分類します。
対象は、テスト用ディレクトリ（`tests/`、`__tests__/`、`spec/`、`fixtures/`など）配下のファイル、`test_*.py`や`*.test.ts`などのテストファイル、`conftest.py`、`pytest.ini`、`tox.ini`、`pyproject.toml`、`setup.cfg`、`package.json`、`Makefile`、`CMakeLists.txt`、Gradleの設定などのテスト実行・ビルド設定、およびrecipeのcheckの`argv`が名指しするファイル（`./check`や`--config=PATH`、`-cPATH`のような短いオプションに続けて書いた値、拡張子のないスクリプト、空白を含むパスの形を含む）、および`python3 -m mod`（`-Im mod`、`-mmod`を含む）が実行するモジュールのファイル（`mod.py`、`mod/__main__.py`、各パッケージの`__init__.py`）です。checkは`/workspace`からargvを実行するため、`python3`のようなコマンド語も同名のリポジトリパスとして扱います（その名前のパスを変更した場合にだけ効きます）。
この分類より前に保存された`low`・`medium`のrisk reportが該当ファイルを含む場合は無効として扱い、previewへ進めません。
実装者がテストを無効化して`verify`を通す経路を、独立review 2件と運用者のrollback承認なしでは通れないようにするためです。
正当なテスト追加・修正でも同じ承認が必要です。

CI設定の変更は`ci_configuration_signal`、エージェント向け指示書の変更は`agent_instruction_signal`として、どちらも`high`に分類します。
Factoryの外で動く検査や、後で動くエージェントの行動を変えるためです。
CI設定の対象は次のとおりです。大文字と小文字は区別せず、どの階層にあっても対象です。

- ディレクトリ配下のすべて: `.azure-pipelines/`、`.buildkite/`、`.circleci/`、`.forgejo/`、`.gitea/`、`.gitlab/`、`.semaphore/`、`.teamcity/`、`.tekton/`、`.woodpecker/`、`.github/workflows/`、`.github/actions/`
- `.yml`と`.yaml`: `.gitlab-ci`、`.travis`、`.appveyor`、`appveyor`、`.drone`、`.woodpecker`、`.cirrus`、`buildkite`、`buildkite/pipeline`、`azure-pipelines`、`bitbucket-pipelines`、`cloudbuild`、`buildspec`
- そのほか: `Jenkinsfile`、`.cirrus.star`、`cloudbuild.json`、`buildkite.json`、`buildkite/pipeline.json`
- `.gitlab-ci`、`azure-pipelines`、`bitbucket-pipelines`、`cloudbuild`、`buildspec`、`Jenkinsfile`は、`azure-pipelines-pr.yml`や`Jenkinsfile.release`のように`-`または`.`で続く名前も含みます。

指示書の対象は、`AGENT.md`、`AGENTS.md`、`CLAUDE.md`、`GEMINI.md`、`CODEX.md`、`QWEN.md`、`WARP.md`（`AGENTS.override.md`のような`.local`、`.override`付きを含む）と、`SKILL.md`、`copilot-instructions.md`、`.cursorrules`、`.windsurfrules`、`.clinerules`、`.roorules`、`.goosehints`、および`.agents/`、`.amazonq/`、`.augment/`、`.claude/`、`.clinerules/`、`.codex/`、`.continue/`、`.cursor/`、`.gemini/`、`.junie/`、`.kiro/`、`.opencode/`、`.roo/`、`.trae/`、`.windsurf/`の配下です。
どちらもここに挙げた名前だけを検出します。ほかのCIサービスやツール、既定以外の場所に置いた設定は検出しないため、`low`や`medium`は安全を意味しません。
`AGENTS.md`、`CLAUDE.md`、`.github/`、`.claude/`などは、この判定より前の編集検査が変更を拒否します。承認しても変更できません。
指示書は文書ですが、回帰checkの対象パスに含めます。`regression_paths`に対応付けたcheckがないとpreviewへ進めません。
この分類より前に保存された`low`・`medium`のrisk reportとreceiptが該当ファイルを含む場合は無効です。
別の理由で`high`と判定済みのrunも、指示書を含む場合はその指示書に対応付けたcheckが新たに必要です。ない場合は新しいrunで判定し直してください。
CIから呼ばれるスクリプト、`Dockerfile`、`SKILL.md`から参照される別の文書、`prompts/`や`agents/`、`commands/`配下の文書は名前だけでは判別できないため、対象外です。
4,000文字を超えるPythonファイルの`import`もbase側からたどるため、削除や改名で影響範囲が増えることがあります。
影響範囲が上限（512ファイル）以内なら、増えた依存は対象を広げるだけです。
上限を超えた場合は`unknown`になります。
省略されたPythonファイルが今回の変更・削除対象だけの場合は、graph側の省略がなくなることで、調査記録の理由`analysis_investigation_resolved`が出なくなることがあります。判定の区分は変わりません。

1行が8,192文字を超えるか、65,536文字を超えるf文字列があるPythonの内容は、固定revisionの再読込でも変更後の内容でも構文解析しません。
扱いは、そのファイルを今回変えるかどうかで分かれます。文書だけの変更には影響しません。

| 上限を超えるファイル | 扱い |
|---|---|
| 今回変更しないファイル | `import`が分からないため、変更するすべてのファイルに依存するとみなします。そのファイルと、そのファイルを`import`するファイル（間接も含む）を影響範囲に加え、理由`conservative_runtime_scope`を記録します。中身は高リスクの兆候の判定にも使います。これだけでは`unknown`にも、全ファイルへの拡大にもなりません。ただし、下の語を含む場合は全ファイルに広げます |
| 変更後の内容が上限を超える（追加、または変更後も超える） | `prospective_parse_incomplete`で`unknown`になります |
| 変更前だけが上限を超える（直す、または削除する） | 変更前の依存が分からないため、固定済み解析に含まれる文書以外の全ファイルを影響範囲にします |

変更しないファイルが上限を超える場合は、動的`import`があるかを構文解析で調べられません。
代わりに全文をNFKC正規化して、次の語を単語として探します。コメントや文字列の中でも、あれば動的`import`と同じ扱いにして、固定済み解析に含まれる文書以外の全ファイルを影響範囲にします（意図して広めに判定します）。

`importlib`、`builtins`、`__builtins__`、`import_module`、`__import__`、`exec`、`eval`、`module_from_spec`、`exec_module`、`load_module`

#### 動的`import`の検出範囲

構文解析できるファイルでは、ファイルごとに次を検出します。

- `__import__`、`import_module`、`exec`、`eval`の呼び出し。`from importlib import import_module as x`や`from builtins import __import__ as x`の別名と、同じファイル内の単純な代入で移した`__import__`、`import_module`系の名前を含みます。
- 属性としての`import_module`、`__import__`、`module_from_spec`、`exec_module`、`load_module`の呼び出し。
- `builtins`、`__builtins__`の添字参照と、`importlib`や`builtins`に対する一部の`getattr`。

次は検出しません。

- 別のモジュールが読み込み関数を別名で公開し、それを呼ぶ場合（例: `a.py`が`from importlib import import_module as load`、別のファイルが`from a import load`して呼ぶ）。
- `exec`や`eval`を別の名前に代入して呼ぶ場合、引数や辞書などに入れて渡してから呼ぶ場合。
- 同じファイルでも、上に挙げた2つ以外の`import`の別名で呼ぶ場合（例: `from builtins import exec as e`のあと`e('x')`、`from importlib.util import module_from_spec as m`のあと`m(s)`）。上限を超える変更しないファイルは、`import`の行に語があるため検出します。
- `runpy`、`pkgutil.resolve_name`など、上に挙げていない読み込み手段。

上限を超える変更しないファイルは、上の語がテキストに現れるかだけを調べます。別モジュールの別名だけを使うファイルは検出しません。

影響範囲に加わったファイルも、受け入れ確認の`regression_paths`に対応付ける必要があります。
対応付けがないと`preview`工程が失敗します。CLIの表示は`operation_failed`と`WorkflowError`だけなので、`status`の`change_risk.affected_paths`とrecipeを見比べてください。
影響範囲や全文の再読込が上限を超える場合は、これまでと同じく`unknown`です。
構文エラーなど、上限以外の理由で解析できないファイルは、変更しないファイルでも`unknown`になります。ただし、長い行か長いf文字列の上限も超えるファイルは、中身を構文解析しないため、上の表の上限を超えるファイルとして扱います。

拡張子の大文字と小文字は区別せず、`.PY`や`.Pyi`もPythonとして判定します。レビュー済みgraphは小文字の拡張子の`import`だけを持つため、大文字を含む拡張子のファイルの依存は、判定時に変更前と変更後の両方を読み直して足します。変更後の側では、同じモジュール名のファイルが複数あり、そのどれかの拡張子が大文字を含む場合は、そのすべてを依存先とみなします。
`factory domain`の自動抽出と対応づけは小文字の`.py`、`.pyi`だけを扱い、ほかは解析していないものとして扱います。

`unknown`は欠落を隠さずに停止する状態です。
`status`の`change_risk.omissions`で理由と対象ファイルを確認し、解析範囲や変更内容を見直して新しいrunで判定し直してください。
`stop_gate.next_action`にも次の手順を示します。
止まるのは`preview`以降です。`implement`工程は`unknown`でも完了し、risk reportを記録します。
`preview`は、承認の前も後も開始できません。CLIの表示は`operation_failed`と`StateError`だけです。`status`の`stop_gate.reason`は`change-risk coverage is unresolved; operator approval cannot waive it`になります。

## 受け入れ確認と影響範囲

`low`以外では、recipeの`category: "acceptance"` checkに`regression_paths`を指定します。
`fixtures/expected.txt`のような検証用のテキストファイルも、文書としては除外せず回帰checkの対象パスに含めます。
保存済みの`low`/`medium`レポートが、固定されたrecipeのcheckが名指しするファイルを変更している場合は、回帰checkを導出せず失敗させます（recipeを考慮せずに評価された古いレポートで高リスクの承認を回避させないため）。
変更された実行対象と、影響する実行可能な依存ファイルをすべて覆います。
静的なPythonだけのプロジェクトではbase側と候補側からたどった依存ファイルを対象にします。
別言語のソースや動的importがある場合は、固定済み解析に含まれる文書以外のファイルすべてを対象にします。
ファイルパスは完全一致で指定し、globは使えません。
Factoryは不足や不正な対応付けがあるとpreviewを止めます。

次の例はrecipeのcheck配列に加えるfragmentです。
実際のコマンドとpathは運用者が対象repository向けに定めます。

```json
{
  "id": "checkout-regression",
  "category": "acceptance",
  "description": "Checkout acceptance check.",
  "argv": ["python3", "-I", "tests/test_checkout.py"],
  "regression_paths": ["src/checkout.py", "src/payments.py"]
}
```

たとえば変更が`src/payments.py`にあり、影響範囲に`src/checkout.py`が含まれるなら、両方を対応付けて関連する振る舞いを確かめます。
`regression_paths`はcheckを選ぶ対応表で、テストの十分性は保証しません。
recipeが必要なファイルを覆わない場合は、受け入れ確認と正確なパスを見直し、既存のrecipe bindingとstage gateに従って新しいrunでやり直します。
recipeをrun途中で黙って差し替えることはできません。

previewは対応check IDを固定します。
`verify`では同じ候補snapshot、image、recipe、risk reportに結び付けて回帰checkを実行します。
失敗やtimeoutはPASSになりません。
対象の期待動作をcheckとpath mappingで確認できるよう修正し、候補やrecipeが変わった場合は新しいrunでrisk report、レビュー、承認を取り直します。

## `high`と`unknown`の運用者承認

`implement`の通常reviewを1件目として数え、workerとは別sessionによる独立reviewを合計2件行います。
両方がrisk reportを確認してPASSした後、運用者が具体的なrollback手順を標準入力から渡して承認します。
承認とrollback planがそろうまでcandidate branchの作成へ進みません。
rollback承認は、運用者が明示的に許可した後にだけ実行してください。
`approval approve`は人による操作の確認として、運用者自身の対話端末（`/dev/tty`）に一度限りのコードを表示し、その入力を求めます。
端末がない実行（モデル駆動のクライアントからの実行など）は拒否します。
これはローカルな手続き上の制御で、認証ではありません。擬似端末を意図的に操作するプロセスは回避できるため、エージェントにこのcommandを実行させないでください。

```sh
cat /private/rollback-plan.txt | python3 plugins/factory/launcher/factory approval approve \
  --repo /path/to/application --run RUN_ID --stage implement \
  --recipe /absolute/path/recipe.json --rollback-plan -
```

`--recipe`には、specの承認時と同じrecipeを指定します。省略すると、recipeに結び付いたrunの承認は失敗します。

rollback planには、戻す対象と操作、復旧後に確かめるhealth/acceptance条件、失敗時の連絡と停止手順を書きます。
CLIは空欄や短すぎる文、復旧と確認の手順が分かれていない文を拒否しますが、計画の実効性までは判定しません。
本文は最大8 KiBで、run stateやreceiptに保存せず、digestだけを記録します。
self-hostのscoped runでは、同じ`--recipe <path> --self-host-grant <absolute-path>`をapproval commandにも付けます。

`unknown`のときはrollback承認をしてもpreviewの停止は解除されません。
まず`change_risk.omissions`に示された欠落を直し、新しいrunでrisk reportとレビューを作り直してください。

既存のstage順、各stageの独立review、model-data consent、recipe binding、previewとverifyの分離はそのままです。
Docker previewのnetwork無効、read-only snapshot、non-root制御も変わりません。
risk reportと承認は現在のimplementation、review、先行stage、report digestに結び付きます。
根拠が変われば承認はstaleになり、履歴を上書きせず新しいレビューと承認が必要です。
risk assessmentがない旧implementationは引き続き読めますが、現在のrunとしてpreviewには進めません。
新しいreceiptはrisk report、regression evidence、承認結果、rollback plan digestを記録します。
既存のversion 1 receiptは従来のschema/digestとして読めますが、current runのverify/serve証明には使えません。
risk承認は外部PRやdeployを行わず、任意の既存gateも免除しません。
詳細は[delivery guide](delivery.md)を参照してください。
