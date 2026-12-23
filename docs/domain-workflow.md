# ドメイン知識と Issue の具体化

ローカル Git リポジトリを対象に、根拠を伴う知識を提案し、承認した内容を再利用できます。依頼の曖昧な点は質問で確認し、依存関係を持つ子 Issue の案にまとめます。GitHub への Issue 作成、モデルへの送信、通常の実行 run の開始は行いません。

## 合成例

以下は対象リポジトリのパスを `APP` に設定した例です。Git のコミットが必要です。コマンドは dark-factory のルートから実行します。

```sh
FACTORY=plugins/factory/bin/factory
printf '%s' '{"entries":[{"id":"order","label":"注文","context":"受注","kind":"term","text":"顧客からの購入依頼","evidence":{"user_quote":"注文は顧客からの購入依頼です"}}],"edges":[]}' |
  "$FACTORY" domain propose --repo "$APP"
```

提案の内容と根拠を確認します。返された `approval_digest` を明示的に指定して同じ入力を渡します。値が変わった場合は改めて提案を確認します。

`domain apply` は、提案を確認した本人が自分の対話端末で実行します。保存する内容、変更前の値、新しい根拠の全文と一度限りのコードが端末に表示され、そのコードを入力した場合だけ保存します。digest は提案を識別する値で、本人の確認の代わりにはなりません。`user_quote` は提案側の申告なので、自分の発言かどうかを画面で確かめてください。

端末がない実行や、コードが違う場合は `human_confirmation_required` で停止し、何も保存しません。同じ入力と digest でやり直せます。確認中に HEAD や知識が変わった場合も保存しないため、改めて提案を作ってください。同じ根拠は一度だけ全文を表示し、以降は番号で示します。保存済みの根拠は位置と冒頭だけを示すので、全文は `domain show` で確認できます。見えない文字は `\u200b` のような表記で示します。長すぎて全体を表示できない提案は `confirmation_too_long` で拒否するので、entries を減らして複数回に分けてください。保存済みの内容と同じ提案は変更がないため、確認なしで `unchanged` を返します。以前の版で保存した知識は、そのまま読めます。

これは手続き上の統制で、認証ではありません。擬似端末を意図的に操作する処理や、同じ利用者の権限で知識ファイルを直接書き換える処理は防げません。エージェントにこのコマンドを実行させないでください。

```sh
printf '%s' '{"entries":[{"id":"order","label":"注文","context":"受注","kind":"term","text":"顧客からの購入依頼","evidence":{"user_quote":"注文は顧客からの購入依頼です"}}],"edges":[]}' |
  "$FACTORY" domain apply --repo "$APP" --approve "$DIGEST"
"$FACTORY" domain show --repo "$APP"
printf '%s' '{"request":"注文を登録し、登録結果を表示する"}' |
  "$FACTORY" domain grill --repo "$APP"
printf '%s' '{"request":"注文を登録し、登録結果を表示する"}' |
  "$FACTORY" domain split --repo "$APP"
```

質問が返った場合は内容を確認し、明示した回答を `answers` に渡して再実行します。分割案の依存関係と根拠を確認してから、必要に応じて別途 Issue を作成します。子 Issue の案は自動投稿されません。

## 根拠と確認範囲

根拠には利用者の明示的な発言または固定した Git ファイルの行と引用を指定します。提案と承認の間に入力や対象が変わった場合は再確認してください。既存知識の意味や適用範囲を変更するときも根拠を確認します。質問の回答は利用者が決めます。

この手順はローカルの合成データを使う例です。実際の GitHub Issue 作成、外部サービスとの同期、別マシンでの共有はこの手順では確認していません。

## 日本語の原資料を使う例

次の例は一時ディレクトリだけを変更します。

```sh
APP=$(mktemp -d)
git -C "$APP" init -q
git -C "$APP" config user.name "Example"
git -C "$APP" config user.email "example@example.invalid"
printf '注文は顧客の購入依頼です。\n' > "$APP/orders.txt"
git -C "$APP" add orders.txt
git -C "$APP" commit -qm "原資料"
FACTORY=plugins/factory/bin/factory
cat > "$APP/proposal.json" <<'JSON'
{"entries":[{"id":"order","label":"注文","context":"受注","kind":"term","text":"顧客の購入依頼","evidence":{"path":"orders.txt","start":1,"end":1,"quote":"注文は顧客の購入依頼です。"}}],"edges":[]}
JSON
"$FACTORY" domain propose --repo "$APP" < "$APP/proposal.json"
```

出力の `approval_digest` と原資料の引用を確認し、同じ入力で承認します。承認後の `show` に `order` が含まれます。

```sh
DIGEST="確認した approval_digest"
"$FACTORY" domain apply --repo "$APP" --approve "$DIGEST" < "$APP/proposal.json"
"$FACTORY" domain show --repo "$APP"
```

`grill` と `split` は依頼から読み取った変更、受け入れ条件、未分類の文を `requirements` に ID 付きで返します。計画の各変更には、対応する ID を `covers` に指定します。対象外とする項目は、理由を添えて最上位の `exclusions`（`[{"requirement":"req-…","reason":"…"}]`）に記録します。背景、見出し、題名、コードブロック（``` か ~~~ で囲んだもの、字下げしたもの）など、変更かどうか判断できない記述は `unclassified` とします。対応が示されるまでは `unconfirmed` と `coverage_notice` で知らせ、`mapped` とは判定しません。変更項目の対応漏れがある計画は `blocked` となり、`coverage.unmapped` に漏れた項目が示されます。`mapped` は宣言された対応がそろったことを示すだけで、内容の十分性は人が確認します。一文に複数の変更を書いた場合は一項目として扱われるため、行を分けて記述してください。

次の入力では質問を一問返します。

```sh
cat > "$APP/refine.json" <<'JSON'
{"request": "注文を登録する。\n注文の結果を表示する", "questions": [{"id": "scope", "question": "取消も対象ですか。", "recommendation": "登録のみ", "options": ["登録のみ", "取消も含む"], "depends_on": [], "context": "受注画面の範囲", "tradeoff": "取消を含めると工数が増える", "change_cost": "後からの変更は画面と検証に影響する"}], "plan": [{"id": "issue-1", "title": "注文登録", "goal": "注文を登録する", "acceptance": ["注文が登録される"], "checks": ["登録結果を確認する"], "out_of_scope": ["取消"], "depends_on": [], "covers": ["req-81446fe60421"]}, {"id": "issue-2", "title": "結果表示", "goal": "注文の結果を表示する", "acceptance": ["登録結果が表示される"], "checks": ["表示結果を確認する"], "out_of_scope": ["取消"], "depends_on": ["issue-1"], "covers": ["req-15f566850921"]}]}
JSON
REFINE_EXAMPLE="$APP/refine.json"
"$FACTORY" domain grill --repo "$APP" < "$APP/refine.json"
```

利用者が「登録のみ」と回答した場合の入力を作ります。

```sh
python3 - "$APP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
value = json.loads((root / "refine.json").read_text())
value["answers"] = [{"question_id": "scope", "answer": "登録のみ"}]
(root / "answered.json").write_text(json.dumps(value, ensure_ascii=False))
PY
"$FACTORY" domain grill --repo "$APP" < "$APP/answered.json"
"$FACTORY" domain split --repo "$APP" < "$APP/answered.json"
```

`grill` の `ready` に回答と `knowledge_proposal`、確認用の `knowledge_review` が含まれます。決定を保存する場合は提案内容を確認し、その提案を `domain apply` で承認します。`split` の `proposed` は二つの案を返し、二件目の `depends_on` は一件目を指します。注文の知識は `source_refs` に反映されます。実際の Issue 登録は別途行います。

## 用語集の抽出と更新

手入力例との重複を避けるため、新しい一時リポジトリで用語集をコミットします。

```sh
APP=$(mktemp -d)
cp "$REFINE_EXAMPLE" "$APP/refine.json"
git -C "$APP" init -q
git -C "$APP" config user.name "Example"
git -C "$APP" config user.email "example@example.invalid"
printf '# 用語集\n- 注文: 顧客の購入依頼\n' > "$APP/用語集.md"
git -C "$APP" add 用語集.md
git -C "$APP" commit -qm "用語集を追加"
printf '%s' '{"paths":["用語集.md"]}' > "$APP/extract.json"
"$FACTORY" domain propose --repo "$APP" < "$APP/extract.json"
```

提案の行番号と定義を確認して `domain apply` に同じ入力と digest を渡します。前節の手入力例と同じ名称がすでにある場合は、重複を確認してください。

利用時の依頼例は「このリポジトリの用語集を読み、根拠を確認して知識の提案を出してください。承認した後、注文登録と結果表示について取消の範囲を一問ずつ確認してください。回答を知識として提案し、承認後に同じ依頼で再利用できることを確かめ、依存関係付きの二件の案を作ってください。外部 Issue は作成しないでください」です。CLI では上記の `paths`、`grill` の回答、`knowledge_proposal` の承認、回答を除いた同じ入力での `grill` と `split` の順に確認します。再利用した決定は `source: existing` と表示されます。

### 回答を保存して再利用する

新しい APP に前節の refine.json を保存してから、質問を確認します。

~~~sh
DIGEST="用語集の提案で確認した digest"
"$FACTORY" domain apply --repo "$APP" --approve "$DIGEST" < "$APP/extract.json"
"$FACTORY" domain grill --repo "$APP" < "$APP/refine.json"
python3 - "$APP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
p = json.loads((root / "refine.json").read_text())
p["answers"] = [{"question_id": "scope", "answer": "登録のみ"}]
(root / "answered.json").write_text(json.dumps(p, ensure_ascii=False))
PY
"$FACTORY" domain grill --repo "$APP" < "$APP/answered.json" > "$APP/ready.json"
python3 - "$APP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
ready = json.loads((root / "ready.json").read_text())
(root / "decision.json").write_text(json.dumps(ready["knowledge_proposal"], ensure_ascii=False))
print(ready["knowledge_review"]["approval_digest"])
PY
~~~

回答と提案を確認した digest で承認します。同じ依頼から回答を除いて再実行すると、保存した決定を再利用します。

~~~sh
DIGEST="確認した decision の digest"
"$FACTORY" domain apply --repo "$APP" --approve "$DIGEST" < "$APP/decision.json"
"$FACTORY" domain grill --repo "$APP" < "$APP/refine.json"
"$FACTORY" domain split --repo "$APP" < "$APP/refine.json"
~~~

### 元 Issue から自動分割する

変更計画を別途用意せず、元 Issue に目的、変更内容、対象外、受け入れ条件が書かれている例です。取消の扱いを質問で確認してから分割します。回答が不足する場合は質問を確認してください。

~~~sh
cat > "$APP/automatic.json" <<'JSON'
{"request":"## 目的\n担当者が注文を確認したい\n## 変更\n注文を登録する\n注文の結果を表示する\n## 対象外\n決済\n## 受け入れ条件\n注文を登録する場合、登録番号を発行する\n注文の結果を表示する場合、登録番号を表示する","questions":[{"id":"scope","question":"取消も対象ですか。","recommendation":"登録のみ","options":["登録のみ","取消も含む"],"depends_on":[],"context":"受注画面の範囲","tradeoff":"取消を含めると工数が増える","change_cost":"後からの変更は画面と検証に影響する"}]}
JSON
"$FACTORY" domain grill --repo "$APP" < "$APP/automatic.json"
python3 - "$APP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
p = json.loads((root / "automatic.json").read_text())
p["answers"] = [{"question_id": "scope", "answer": "登録のみ"}]
(root / "automatic-answered.json").write_text(json.dumps(p, ensure_ascii=False))
PY
"$FACTORY" domain split --repo "$APP" < "$APP/automatic-answered.json"
~~~

出力の `issues` に登録と結果表示の二件が含まれます。依存関係が必要な場合は根拠を確認して計画に明示してください。

### 原資料の変更を反映する

用語集を変更してコミットすると、古い根拠は `show` の `stale` に現れます。以前の定義と根拠を確認し、同じ ID の提案に古い根拠 ID を明示して差し替えます。以下は用語集だけを登録した合成例です。

```sh
git -C "$APP" add .dark-factory/domain/knowledge.json
git -C "$APP" commit -qm "承認した知識を保存"
printf '# 用語集\n- 注文: 顧客による商品の購入依頼\n' > "$APP/用語集.md"
git -C "$APP" add 用語集.md
git -C "$APP" commit -qm "注文の定義を更新"
"$FACTORY" domain show --repo "$APP" > "$APP/graph.json"
python3 - "$APP" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
graph = json.loads((root / "graph.json").read_text())
node = next(n for n in graph["nodes"] if n["label"] == "注文" and n["context"] == "用語集.md")
entry = {k: node[k] for k in ("id", "label", "context", "kind", "aliases", "prohibited")}
entry.update(text="顧客による商品の購入依頼", withdraw_sources=list(node["sources"]),
             evidence={"path":"用語集.md","start":2,"end":2,"quote":"- 注文: 顧客による商品の購入依頼"})
(root / "updated.json").write_text(json.dumps({"entries":[entry],"edges":[]}, ensure_ascii=False))
PY
"$FACTORY" domain propose --repo "$APP" < "$APP/updated.json"
```

新しい引用と撤回対象を確認して、新しい digest で `domain apply` を実行します。古い承認 digest は再利用しません。
