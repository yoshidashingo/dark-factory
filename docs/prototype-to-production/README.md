# すでにプロトタイプで作ったアプリへの Factory 導入ガイド

AIとの対話で作った試作（バイブコーディングの成果物）に、Factory を入れて、
次の変更をレビューできる形で受け取るまでの手順です。
2つの小さなアプリで実際に試した結果を載せています。

> **版について。** このガイドは 0.19.0 向けです。実行結果は、0.17.0 の公開前に
> `main` の `e74d7cd`（版番号 0.16.0）で確かめたもので、0.17.0、0.17.1、0.17.2、0.17.4、0.18.0、0.18.1、0.18.3、0.18.4、0.18.5、0.18.6、0.18.7、0.18.8、0.19.0 では再確認していません。
> ファイルの保存先の記述は 0.17.1 に合わせて書き換えたもので、実行して確かめてはいません。
> その後 [#142](https://github.com/yoshidashingo/factory/pull/142) がマージされた `main`（`382a96a`）では、
> モデルを使う工程を再実行していません。
> 公開後は `git clone --branch v0.19.0` で版を固定してください。

## 結論：どこまで進んだか

| 試作 | 依頼した変更 | 結果 |
| --- | --- | --- |
| HRMS（Python） | 目標の達成判定を、丸める前の値で行う | レポートまで完走。リスク `medium` |
| 漫画家になろう（JavaScript） | 選べない人数とコマ数の組み合わせを断る | 実装まで成功。リスク `high` のため、人のロールバック承認の手前で停止 |

どちらも、この導入ガイドのために新しく作った架空の小さな試作です。実在の製品のコードや
データは含みません。

## 全体の流れ

| 手順 | すること | 次へ渡すもの |
| --- | --- | --- |
| 1 | 試作をGitで固定する | コミット |
| 2 | 試作が何をするかを短く書く | README |
| 3 | 分析してソースグラフを作る | run ID |
| 4 | 変更の依頼を1件書く | Issue |
| 5 | 確かめ方をレシピにする | レシピ（JSON） |
| 6 | 仕様を作って確認する | 承認された要件と仕様 |
| 7 | 実装する | 差分とリスク評価 |
| 8 | プレビュー、検証、レポート | レビュー用ブランチと `report.md` |
| 9 | 人が確認して取り込む | 取り込むかどうかの判断 |

## 始める前に

- Git、Python 3.12 か 3.14、ローカルの Docker Engine
- サインイン済みのモデル CLI を1つ。Codex CLI 0.162.1（既定）か、Claude Code 2.1.351 以降の 2.x
- レシピで使う Docker イメージを取得済みであること（Factory は取得しません）
- モデルに送ってよいコードだけのリポジトリ。秘密情報、顧客情報、実データは入れないでください

今回の実行環境は Linux、Python 3.13.18、Claude Code 2.1.358、Docker 29.10.2 です。
Codex CLI、macOS、WSL、Python 3.14 以降では、この手順を確かめていません。

> **組織が Claude Code の hook を管理している環境では、Claude Code を使わないでください。**
> 管理された hook は Factory の呼び出しにも適用され、送信内容が hook に渡るおそれがあります。
> Factory は呼び出しの前に、その hook を検知することも防ぐこともできません。
> このガイドの Claude Code の例を実行する前に確認してください（[モデルの実行環境](../runtime-controls.md#agent-runtime)）。

作業用のフォルダーを作り、その中に factory を clone します。以降のコマンドはこの `trial` で実行します。

```sh
mkdir trial
cd trial
git clone https://github.com/yoshidashingo/factory.git
F="$PWD/factory/plugins/factory/launcher/factory"
python3 "$F" workflow
```

0.18.8 以前の版に固定した場合は、起動スクリプトの場所が違うため、`F` を `"$PWD/factory/plugins/factory/bin/factory"` にします。

以降は Claude Code で実行する例です。Codex CLI を使う場合は `--agent-runtime claude-code` を外します。

## 題材の試作を用意する

自分の試作がある場合は、手順1に進んでください。

```sh
mkdir hrms mangaka
```

<details>
<summary>HRMS の試作（progress.py、app.py、README.md）</summary>

```sh
cat > hrms/progress.py <<'EOF'
"""目標の達成状況を表示用にまとめる（試作）。"""


def summarize(done, total, target_percent):
    percent = round(done / total * 100)
    return {"percent": percent, "achieved": percent >= target_percent}
EOF
cat > hrms/app.py <<'EOF'
"""python3 app.py を実行して http://127.0.0.1:8000 を開く（試作）。"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

from progress import summarize


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(summarize(92, 100, 90)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
EOF
cat > hrms/README.md <<'EOF'
# HRMS 試作

目標の達成状況を表示する試作です。データは架空の値です。

- `progress.py`: 対象件数と達成件数から、達成率と達成かどうかを返す。
- `app.py`: 結果をJSONで返す。
- 総合評価は人が決める。この試作は自動で決めない。
EOF
```

</details>

<details>
<summary>漫画家になろうの試作（game.js、index.html、README.md）</summary>

```sh
cat > mangaka/game.js <<'EOF'
// 試作: コマを担当者に順番に割り当てる
export function assignPanels(players, panels) {
  const result = [];
  for (let i = 0; i < panels; i++) {
    result.push({ panel: i + 1, player: (i % players) + 1 });
  }
  return result;
}
EOF
cat > mangaka/index.html <<'EOF'
<!doctype html>
<meta charset="utf-8">
<title>漫画家になろう 試作</title>
<h1>漫画家になろう 試作</h1>
<pre id="out"></pre>
<script type="module">
  import { assignPanels } from "./game.js";
  document.getElementById("out").textContent = JSON.stringify(assignPanels(3, 6), null, 2);
</script>
EOF
cat > mangaka/README.md <<'EOF'
# 漫画家になろう 試作

2〜4人でコマを分担して漫画を描くゲームの試作です。

- `game.js`: コマを担当者へ順番に割り当てる。
- `index.html`: 割り当て結果を表示する。
EOF
```

</details>

HRMS の試作には、89.5% が 90% に丸められて「達成」になる不具合があります。
漫画の試作は、5人で4コマのような想定外の指定もそのまま受け付けます。

## 1. 試作を固定する

Factory はコミット済みのファイルだけを読みます。コミットする前に、`.env`、鍵、実データが
入っていないかを確認し、必要なら `.gitignore` に加えてください。ファイルは名前を指定して追加します。

```sh
git -C hrms init
git -C hrms add progress.py app.py README.md
git -C hrms diff --cached
git -C hrms commit -m "Record prototype"
```

漫画の試作も同じ手順で `game.js`、`index.html`、`README.md` をコミットします。
認証情報らしい記述があると分析は止まります（[対処方法](../runtime-controls.md#files-that-stop-source-analysis)）。

## 2. 試作が何をするかを書く

バイブコーディングの試作は、意図がコードにしか残っていないことがあります。README に
「各ファイルの役割」と「決めたこと」を数行で書いてコミットします。上の例では
「総合評価は人が決める」がこれにあたります。
まだ決まっていないことは、決まったように書かず「未決」と書いてください。
コードが1行もない場合は、この手順ではなく、[READMEの「空のプロジェクトから始める」](../../README-ja.md#空のプロジェクトから始める)の手順を使います。

## 3. 分析してソースグラフを作る

```sh
python3 "$F" start --repo "$PWD/hrms" --through graph \
  --agent-runtime claude-code --allow-model-data
```

`--allow-model-data` は、コードなどをモデルに送ることへの同意です。
出力の `run_id` を控えます。今回は `paused_for_issue`（依頼待ち）で止まりました。
アプリには `codekb/graphs/graph.json` がステージされます。コミットするかは中身を見て決めてください。
解析対象に4,000文字を超える Python ファイルがある run は、版5のグラフを作ります。
v0.16.0 など版5に対応していない版で扱うと、必ず停止するとは限りません。
操作によって、拒否する、情報が欠けたまま成功する、版を確かめずに処理を続ける、のいずれかになります。
版を戻す前に[互換性の説明](../compatibility.md#ソースグラフの版54000文字を超えるpythonファイルのimport)を確認してください。

```sh
RUN=出力のrun_id
python3 "$F" graph query --repo "$PWD/hrms" --run "$RUN" progress
```

## 4. 変更の依頼を1件書く

最初は、入力と期待する出力を例で書ける小さな変更を選びます。
受け入れ条件と「対象外」を書くと、仕様の解釈がぶれにくくなります。
今回は GitHub に投稿せず、JSON ファイル（`--issue-fixture`）で渡しました。

<details>
<summary>hrms-issue.json</summary>

```json
{"number":1,"state":"OPEN","url":"https://github.com/example/hrms-sample/issues/1","repository":"example/hrms-sample",
"title":"達成かどうかを丸める前の値で判定する",
"body":"progress.py の summarize(done, total, target_percent) だけを変更する。done、total、target_percent は整数で、0 <= done <= total、1 <= target_percent <= 100。戻り値は辞書 {\"percent\": ..., \"achieved\": ...}。\n\n受け入れ条件:\n1. total が 1 以上のとき、achieved は丸める前の比で判定する。done * 100 >= target_percent * total なら true。\n2. total が 1 以上のとき、percent は done * 100 / total を小数点以下切り捨てた整数。\n3. total が 0 のときは percent と achieved を両方とも null（Python の None）にする。例外を出さない。\n4. 例: (895, 1000, 90) は percent 89、achieved false。(92, 100, 90) は percent 92、achieved true。(0, 0, 90) は両方 None。\n\n対象外: 上の範囲を外れる入力の扱い、app.py と README.md の変更、テストファイルの追加。"}
```

</details>

<details>
<summary>mangaka-issue.json</summary>

```json
{"number":1,"state":"OPEN","url":"https://github.com/example/mangaka-sample/issues/1","repository":"example/mangaka-sample",
"title":"選べない人数とコマ数の組み合わせを断る",
"body":"game.js の assignPanels(players, panels) だけを変更する。\n\n受け入れ条件:\n1. 許可する組み合わせ (players, panels) は (2,4) (2,6) (3,3) (3,6) (4,4) の5つだけ。\n2. 許可する組み合わせでは、これまでと同じ配列を返す。要素は {panel, player} で、panel は1から順、player は1から players まで順番に繰り返す。\n3. それ以外の引数（数値でない値を含む）では RangeError を投げる。\n\n対象外: index.html と README.md の変更、テストファイルの追加。"}
```

</details>

実際の案件では GitHub Issue に書き、`--issue "owner/repository#番号"` で指定します
（`gh` のサインインと、同じリポジトリを指す `origin` が必要です）。

## 5. 確かめ方をレシピにする

試作にはテストがないことが多いので、確かめ方はレシピに書きます。レシピはアプリのリポジトリの外に置きます。

| 分類 | 確かめること | HRMS の例 |
| --- | --- | --- |
| `static` | 壊れた構文がない | すべての Python ファイルを解析する |
| `acceptance` | 依頼の条件を満たす | Issue の3つの例 |
| `red_team` | 例以外の入力でも破れない | `total` が0〜200、`done` が0〜`total` の範囲で、目標値1・50・90・100の4種類を整数計算と照合する（目標値は全通りではない） |

`acceptance` の `regression_paths` には、影響するファイルを漏れなく書きます。
コマンドは `argv` の配列で書き、制御文字（改行を含む）は入れられません。
掲載している HRMS のレシピは、実行後のレビューで結果の型の確認（`percent` は整数、`achieved` は真偽値）を
足しています。このガイドの HRMS の実行結果は、足す前のレシピのもので、足した後はモデルを使う工程を再実行していません。

今回、改行入りの JavaScript を渡したレシピは `invalid_recipe` で拒否されました。

<details>
<summary>hrms-recipe.json</summary>

```json
{
  "version": 1,
  "image": "python:3.11-slim",
  "argv": [
    "python3",
    "-I",
    "-m",
    "http.server",
    "8000",
    "--bind",
    "127.0.0.1",
    "--directory",
    "/workspace"
  ],
  "port": 8000,
  "health_path": "/progress.py",
  "checks": [
    {
      "id": "syntax",
      "category": "static",
      "description": "Parse every Python file.",
      "argv": [
        "python3",
        "-I",
        "-B",
        "-c",
        "import ast,pathlib; [ast.parse(p.read_bytes()) for p in pathlib.Path('/workspace').rglob('*.py')]; print('parsed')"
      ],
      "timeout_seconds": 30
    },
    {
      "id": "examples",
      "category": "acceptance",
      "description": "The three examples of the issue: (895,1000,90) gives percent 89 and achieved false, (92,100,90) gives 92 and true, (0,0,90) gives None and None.",
      "argv": [
        "python3",
        "-I",
        "-B",
        "-c",
        "exec(\"import sys\\nsys.path.insert(0, '/workspace')\\nfrom progress import summarize\\nassert summarize(895, 1000, 90) == {'percent': 89, 'achieved': False}\\nassert summarize(92, 100, 90) == {'percent': 92, 'achieved': True}\\nassert summarize(0, 0, 90) == {'percent': None, 'achieved': None}\\nassert type(summarize(895, 1000, 90)['percent']) is int and type(summarize(92, 100, 90)['percent']) is int\\nassert type(summarize(895, 1000, 90)['achieved']) is bool and type(summarize(92, 100, 90)['achieved']) is bool\\nprint('3 examples passed')\\n\")"
      ],
      "timeout_seconds": 30,
      "regression_paths": [
        "progress.py",
        "app.py"
      ]
    },
    {
      "id": "all-small",
      "category": "red_team",
      "description": "Every done and total up to 200 with targets 1, 50, 90 and 100, compared with integer arithmetic, including the result types.",
      "argv": [
        "python3",
        "-I",
        "-B",
        "-c",
        "exec(\"import sys\\nsys.path.insert(0, '/workspace')\\nfrom progress import summarize\\nn = 0\\nfor total in range(0, 201):\\n    for done in range(0, total + 1):\\n        for target in (1, 50, 90, 100):\\n            got = summarize(done, total, target)\\n            want = {'percent': None, 'achieved': None} if total == 0 else {'percent': done * 100 // total, 'achieved': done * 100 >= target * total}\\n            assert got == want, (done, total, target, got, want)\\n            assert total == 0 or (type(got['percent']) is int and type(got['achieved']) is bool), (done, total, target, got)\\n            n += 1\\nprint(n, 'cases passed')\\n\")"
      ],
      "timeout_seconds": 60
    }
  ]
}
```

</details>

<details>
<summary>mangaka-recipe.json</summary>

```json
{
  "version": 1,
  "image": "node:22-slim",
  "argv": [
    "node",
    "--input-type=module",
    "-e",
    "import http from 'node:http'; import fs from 'node:fs'; http.createServer((q,r)=>{r.end(fs.readFileSync('/workspace/index.html'))}).listen(8000,'127.0.0.1')"
  ],
  "port": 8000,
  "health_path": "/",
  "checks": [
    {
      "id": "syntax",
      "category": "static",
      "description": "Check the syntax of game.js.",
      "argv": [
        "node",
        "--check",
        "/workspace/game.js"
      ],
      "timeout_seconds": 30
    },
    {
      "id": "combinations",
      "category": "acceptance",
      "description": "The five allowed combinations return the same arrays as before; other examples throw RangeError.",
      "argv": [
        "node",
        "--input-type=module",
        "-e",
        "import {assignPanels} from '/workspace/game.js'; import assert from 'node:assert/strict'; for (const [p, n] of [[2,4],[2,6],[3,3],[3,6],[4,4]]) { assert.deepEqual(assignPanels(p, n), Array.from({length: n}, (_, i) => ({panel: i+1, player: (i % p)+1}))); } for (const [p, n] of [[1,4],[2,3],[4,6],[5,4],[0,0]]) assert.throws(() => assignPanels(p, n), RangeError); console.log('allowed and rejected examples passed');"
      ],
      "timeout_seconds": 30,
      "regression_paths": [
        "game.js",
        "index.html",
        "README.md"
      ]
    },
    {
      "id": "grid",
      "category": "red_team",
      "description": "All integer pairs from -1 to 8 players and -1 to 12 panels, plus non-integer and non-number arguments.",
      "argv": [
        "node",
        "--input-type=module",
        "-e",
        "import {assignPanels} from '/workspace/game.js'; import assert from 'node:assert/strict'; const ok = new Set(['2,4','2,6','3,3','3,6','4,4']); for (let p = -1; p <= 8; p++) for (let n = -1; n <= 12; n++) { if (ok.has(p+','+n)) assert.equal(assignPanels(p, n).length, n); else assert.throws(() => assignPanels(p, n), RangeError); } for (const bad of [['2',4],[2,'4'],[2.5,4],[null,4],[undefined,undefined],[NaN,4],['3',3]]) assert.throws(() => assignPanels(...bad), RangeError); console.log('grid and wrong types passed');"
      ],
      "timeout_seconds": 30
    }
  ]
}
```

</details>

上の JSON をそれぞれ `trial` 直下に保存し、イメージを取得してから検査します。

```sh
docker pull python:3.11-slim
docker pull node:22-slim
python3 factory/scripts/factory_recipe_check.py --repo hrms --recipe hrms-recipe.json
```

## 6. 仕様を作って確認する

手順3の run に依頼を結び付け、仕様まで進めます。レシピはここで指定します。

```sh
python3 "$F" issue --repo "$PWD/hrms" --run "$RUN" \
  --issue "example/hrms-sample#1" --issue-fixture "$PWD/hrms-issue.json" \
  --recipe "$PWD/hrms-recipe.json" --through spec \
  --agent-runtime claude-code --allow-model-data
```

今回は2件とも、依頼が `adopt`（採用）になり、質問は出ずに仕様が通りました。
次へ進む前に、`status` の `acceptance_mapping` で、各要件がどの検査に対応するかを読んでください。

```sh
python3 "$F" status --repo "$PWD/hrms" --run "$RUN"
```

レシピなしで仕様が通った run は、プレビューへ進めません。`regression_paths` に漏れがあると
プレビューの前で止まり、レシピを直して新しい run を始める必要があります。

質問で止まった場合は[要件の確認と再開](../clarification.md)に従い、人が回答します。

## 7. 実装する

```sh
python3 "$F" start --repo "$PWD/hrms" --run "$RUN" \
  --recipe "$PWD/hrms-recipe.json" --through implement \
  --agent-runtime claude-code --allow-model-data
```

### 漫画の試作は、ここで止まりました

漫画の試作も、手順3、6、7を同じように実行します。そのとき `hrms` を `mangaka` に、
`$RUN` を `$MANGA_RUN` に置き換えます（依頼は `example/mangaka-sample#1`、ファイルは
`mangaka-issue.json` と `mangaka-recipe.json`）。手順3の出力の run ID を、次のように入れてから
手順6、7を実行してください。

```sh
MANGA_RUN=漫画の手順3で出たrun_id
```

実装は通りましたが、リスクは `high` でした。主な理由は `verification_control_signal` です。
このレシピの検査の `argv` が、変更する `game.js` を名指ししているためです。
**検査が名指しするファイルを変更すると `high` になります**（[変更リスク](../change-risk.md)）。
`conservative_runtime_scope` は、Python 以外のコードがあり影響範囲を広く取ったことを示します。
ほかの理由コードは `business_logic_change` と `dependency_impact` です。

`status` は、次のような人の操作を求めます。**エージェントに実行させず、人が自分の端末で**
ロールバック計画を確認し、表示されたコードを入力します。
`rollback-plan.txt` は人が書きます。戻す対象と操作、戻したあとに確かめること、失敗時の連絡と停止の手順を
書いてください（[変更リスク](../change-risk.md)）。

```sh
cat rollback-plan.txt | python3 "$F" approval approve --repo "$PWD/mangaka" \
  --run "$MANGA_RUN" --stage implement --recipe "$PWD/mangaka-recipe.json" --rollback-plan -
```

今回はこの承認を行っていないため、漫画の試作の手順8以降は未実行です。

## 8. プレビュー、検証、レポート

```sh
python3 "$F" start --repo "$PWD/hrms" --run "$RUN" \
  --recipe "$PWD/hrms-recipe.json" --through report \
  --agent-runtime claude-code --allow-model-data
```

HRMS では、ブランチ `factory/<run_id>` が作られ、3つの検査がすべて PASS しました（型の確認を足す前のレシピでの結果です）。
差分は `progress.py` の1ファイルだけです。

```diff
diff --git a/progress.py b/progress.py
index 22358d4..50c64ae 100644
--- a/progress.py
+++ b/progress.py
@@ -2,5 +2,8 @@
 
 
 def summarize(done, total, target_percent):
-    percent = round(done / total * 100)
-    return {"percent": percent, "achieved": percent >= target_percent}
+    if total == 0:
+        return {"percent": None, "achieved": None}
+    percent = done * 100 // total
+    achieved = done * 100 >= target_percent * total
+    return {"percent": percent, "achieved": achieved}
```

レポートは `status` の `report_path` で場所を確認して読みます。

## 9. 人が確認して取り込む

レポートの「Change summary」「Acceptance criteria」「Change risk」「Verification」と差分を読みます。
検査の合格が示すのは、レシピに書いた範囲だけです。

```sh
git -C hrms diff "HEAD...factory/$RUN"
python3 "$F" serve --repo "$PWD/hrms" --run "$RUN" --recipe "$PWD/hrms-recipe.json"
```

このレシピのプレビューはファイルを配信するだけで、試作のアプリ自体は動きません。
HRMS の `app.py` は実行されず、漫画のレシピはどのパスにも `index.html` を返すため画面は動きません。
画面まで確かめたい場合は、手順5の時点でレシピの起動コマンドをアプリに合わせて書いてください。
仕様の承認後にレシピを変えると、新しい run が必要です。

取り込む前に、アプリのリポジトリにステージされた `codekb/` を片付けます。
ステージしたまま別のコミットが増えると、マージが止まることがあります。

```sh
git -C hrms status
git -C hrms diff --cached
```

残すなら中身を確認してコミットします。残さないなら `git -C hrms restore --staged --worktree codekb` で
最後のコミットの状態に戻します。新しく作られたファイルは消えます。ステージから外すだけでファイルを残すと、
次の run が `graph` で止まります。そのあと、通常の Git 手順でマージします。

```sh
git -C hrms merge "factory/$RUN"
```

Factory は push、Pull Request の作成、デプロイをしません。本番に出す前に、移行先の運用手順で
認証、権限、データの保存、監視、切り戻しを別に決めてください。今回の試作はどれも扱っていません。

今回は別の場所に clone して取り込みを確かめました。`(895, 1000, 90)` は 89%・未達成、`(92, 100, 90)` は
92%・達成、`(0, 0, 90)` は判定なしになりました。

## かかった時間

| 手順 | HRMS | 漫画家になろう |
| --- | --- | --- |
| 分析とグラフ（手順3） | 約3分半 | 約3分 |
| 依頼の判定と仕様まで（手順6） | 約16分 | 約16分半 |
| 実装（手順7） | 約2分 | 約7分 |
| プレビューからレポート（手順8） | 約10分 | 未実行 |

手順3から7は2つを並行して実行し、HRMS の手順8は単独で実行した、1回の実測です。モデル、コードの大きさ、混雑で変わります。

## 自分の試作に置き換える

1. 最初の依頼は、1つの関数や画面の振る舞いに絞る。認証、支払い、データベースの変更は後にする。
2. 依頼の例は、境界の値（丸め、0件、想定外の人数）を含める。
3. 画面しかない試作は、判定や計算を関数に分けてから始めると、レシピで確かめやすい。
4. 検査の `argv` が変更対象のファイルを名指しすると `high` になる。検査の書き方を決める前に知っておく。
5. 止まったら `status` の `next_action` を先に読む（[README の「runが止まったら」](../../README-ja.md#runが止まったら)）。

## 関連する資料

- [依頼の始め方と、扱わない範囲](../entry-points.md)
- [今回の実行記録](verification.md)
- [0.14.11 向けの旧演習](field-master-lab/)（[ZIP](field-master-lab.zip)）。この版向けには確かめていません。
- このガイドの [HTML](guide.html) 版と [PDF](guide.pdf) 版。PDF版は HTML版と同じ 0.19.0 の時点の内容です。
