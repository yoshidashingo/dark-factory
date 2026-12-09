# 注文状態遷移のLean検証パイロット

受け入れ条件F11に対し、小さな状態遷移モデルで実現可能性を確認する。モデルは注文状態を`pending`、`paid`、`cancelled`、`shipped`、イベントを`pay`、`cancel`、`ship`とし、遷移結果を`rejected`または`accepted nextState`で表す。定理は、`cancelled`に対するすべてのイベントが拒否されることを示す。

Lean 4.31.0とLean標準ライブラリのみを使う。固定バージョンは[`formal/lean-toolchain`](../formal/lean-toolchain)に記録した。モデル、定理、実行可能な代表fixtureは[`formal/OrderModel.lean`](../formal/OrderModel.lean)、[`formal/OrderInvariant.lean`](../formal/OrderInvariant.lean)、[`formal/runtime_order_model.py`](../formal/runtime_order_model.py)にある。

## 再現方法

Lean 4.31.0の実行ファイルを`FACTORY_LEAN`に指定するか、同じバージョンの`lean`を`PATH`に置き、次を実行すると、Leanの証明とmutant検査を含む全テストが動く。

```sh
FACTORY_LEAN=/path/to/lean-4.31.0/bin/lean python3 -m unittest discover -s tests -p test_lean.py
```

テストはLeanのバージョンが4.31.0であることを確認する。両Leanファイルを`-DwarningAsError=true`付きでコンパイルし、不変条件の`#print axioms`が「does not depend on any axioms」と報告することを確認する。生成物はリポジトリ外の一時ディレクトリに置く。

`FACTORY_LEAN`が未指定で、`PATH`にも`lean`がない場合はLean依存の2テストを明示的にskipする。Pythonの代表fixtureとmutantを確認するテストは、Leanの有無にかかわらず実行する。`FACTORY_LEAN`を明示した場合は、実行ファイルが見つからない場合も、バージョンが4.31.0でない場合もテストを失敗させる。

さらにモデルの一節だけを一時コピー上で変更する。mutantと「キャンセル後に出荷できる」という肯定的な証人はLeanでコンパイルできる一方、変更していない`cancelled_event_is_rejected`定理は`ship`ケースの反例で失敗しなければならない。別の実行時テストではPythonの代表fixtureに全イベントを適用し、同じ一節のmutantが同じ受け入れ条件に違反することを確かめる。ツールチェーン不足や構文エラーを反例の証拠として数えない。

## 対象範囲と対応関係

定理が証明するのは、この有限なLean遷移関数において、キャンセル済み注文に対するモデル内イベントがすべて拒否されることに限られる。factory plugin、顧客アプリケーション、データベース、イベントハンドラー、並行実行、永続化、外部副作用、fixtureに含めていない状態やイベントの性質は証明しない。Pythonテストは、代表的な実行モデルにも同じ性質と反例を適用できることを示すが、実製品コードがこのモデルを実装していることまでは示さない。実製品との対応を強めるには、実際のイベントハンドラーから遷移ケースへの対応表を作り、その実装に対しても性質を実行テストする必要がある。

## 任意のオペレーター検査

Lean 4.31.0とPythonを含む、オペレーターが信頼する不変のローカルイメージがある場合、オペレーター作成のpreview recipeで`checks`の`static`項目として次のargvを実行できる。

```json
["env", "FACTORY_LEAN=lean", "python3", "-I", "-m", "unittest", "discover", "-s", "/workspace/tests", "-p", "test_lean.py"]
```

テストはコンパイル成果物を`/tmp`配下に置くため、読み取り専用snapshotには書き込まない。既存のpreview runnerはrecipeに明示されたargvをローカルコンテナ内で実行する。オペレーターがrecipeとイメージのdigestを選ぶ。このパイロットはLean実行をspec stageへ追加しない。spec stageの通常の文章成果物には、検証したい性質や形式化案を記録できるが、モデルが選んだコマンドや任意の生成Leanコードを実行する機能は追加していない。

Leanの[公式言語リファレンス](https://lean-lang.org/doc/reference/latest/)と、固定した[Lean 4.31.0リリース](https://github.com/leanprover/lean4/releases/tag/v4.31.0)を参照。
