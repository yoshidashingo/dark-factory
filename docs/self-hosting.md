# dark-factory の self-hosting 運用

このガイドは、dark-factory が自分自身の変更候補を作るローカル運用を説明します。候補は開始時に固定したコミットから作る review branch に記録します。対象 checkout の branch、HEAD、index、作業ツリーは変更しません。branch の作成だけで検証や昇格が完了したとは判断しません。

## 実行前に固定するもの

対象 checkout の外で管理する次の値を用意します。

- `base_revision`: 対象 checkout の完全な Git commit ID。
- issue 参照と `issue_sha256`: 指定した issue の repository、番号、title、body、固定元を結ぶ値。
- `runner_sha256`: 対象 checkout の外にある信頼済み Factory runner の fingerprint。
- operator が作成した recipe と、その正規化済み内容の `recipe_sha256`。
- recipe 内の immutable な Docker image ID。
- 許可する repository 相対パスを列挙した grant。

runner と grant、recipe は対象 repository と Git common directory の外に置きます。grant と recipe は operator が確認した regular file とし、パス、ファイル権限、固定値が実行時にも一致する必要があります。モデルへデータを送る場合は、既存の `--allow-model-data` を明示してください。許可は各段階に必要な範囲に限ります。

Python 3.12 か 3.14 を使ってください。通常の unscoped command は `python3 plugins/factory/bin/factory ...` の形で起動できます。直接実行する `plugins/factory/bin/factory ...` は shebang で `-I -S -B` を指定します。`python3` から scoped operation や `self-host` command を実行する場合も、Python 起動時に同じ flag を指定してください。実行開始前に隔離 flag がない場合、runner は拒否します。

```sh
python3 -I -S -B /path/to/dark-factory/plugins/factory/bin/factory self-host identity
```

隔離 runner は site 初期化と環境由来の import path を使わず、fingerprint 済みの source bytes から Factory module を読み込みます。`self-host identity` は active runner fingerprint と、秘密 path を出さない Python version/isolation 要約を返します。

scoped runner に既存の `__pycache__`、`.pyc`、未知の runtime module、入れ子の package、symlink、plugin root 直下の `.py` が見つかった場合は起動しません。runner はこれらを削除しません。通常の `python3` import と unittest は標準の cache 生成を続けられます。通常の直接起動も source loader を使い、cache を実行しません。scoped runner には、開発用 import が作った cache を含まない独立 install または配布 fixture を使ってください。

## grant のパス分類

self-host grant は版付きの肯定リストを使い、一覧にないパスは拒否します。パスは最大12件で、文字の格納名は変換しません。比較時には NFC、casefold、既知の無視文字を使い、Windows 互換性と衝突も確認します。

Policy version 1 では次の区分を適用します。

| 区分 | 対象 |
| --- | --- |
| ordinary | README と許可済みの文書。`docs/lean.md` は検証用文書として別区分です。 |
| execution | `agents.py`、`branch.py`、`cli.py`、`delivery.py`、`events.py`、`issue_intake.py`、`knowledge.py`、`preview.py`、`retry_policy.py`、`runtime_auth.py`、`runtime_profile.py`、`sources.py`、`state.py`、`workflow.py` の正確な runtime path。 |
| verification | 明示登録済みの unittest、Lean model、Lean 設定の説明。 |
| hard deny | 不明な plugin、配布 metadata、runner launcher、self-host policy 自身、CI/build/toolchain、Git/agent/editor/devcontainer/hook 設定、秘密を含むパス。 |

execution path と verification path は同じ grant に含められません。CI、ビルド、Lean toolchain、コンテナ設定と agent/editor 設定は、grant を明示しても拒否されます。新しいファイルを許可する場合は policy と runtime inventory の両方に正確なパスを登録し、独立レビューを受けてください。unknown path を通す fallback はありません。

runner は実行器・base・issue・recipe・image と grant path を照合します。古い記録は参照できますが、現行 policy で再検証できない path や execution と verification が混在する grant は再利用できません。新しい grant を別の目的で作り、固定値と範囲を改めて確認してください。

## 起動と同じ run の再開

固定した checkout、issue、grant、recipe を使って開始します。

```sh
python3 -I -S -B plugins/factory/bin/factory start \
  --repo /absolute/path/to/dark-factory \
  --issue "owner/repository#123" \
  --self-host-grant /absolute/path/outside/repository/grant.json \
  --recipe /absolute/path/outside/repository/preview-recipe.json \
  --allow-model-data
```

表示された run ID を記録します。状態確認には同じ run の `status` を使います。

```sh
python3 -I -S -B plugins/factory/bin/factory status \
  --repo /absolute/path/to/dark-factory \
  --run RUN_ID \
  --self-host-grant /absolute/path/outside/repository/grant.json
```

`status` は保存済みの状態、停止理由、各 stage の review/check 結果を読み取って表示します。`status` の表示だけでは stage の実行、branch の内容、公開状態を証明しません。実際の成果物と状態を確認してください。

実行が中断された場合は、同じ repository、run ID、grant、recipe、必要な明示許可を指定して再開します。base、issue、recipe、image、runner、または grant が一致しないときは停止し、既存 run に別の入力を差し込みません。候補や入力を変更する必要がある場合は新しい run と新しい承認を使います。

## serve と report の確認

検証済みの preview を確認する場合は、同じ run の `serve` を起動します。serve は operator recipe、固定 image、grant を照合し、承認済み snapshot を loopback で提供します。指定した TTL または Ctrl+C で終了し、終了後の URL は利用できません。

```sh
python3 -I -S -B plugins/factory/bin/factory serve \
  --repo /absolute/path/to/dark-factory \
  --run RUN_ID \
  --self-host-grant /absolute/path/outside/repository/grant.json \
  --recipe /absolute/path/outside/repository/preview-recipe.json
```

`report` は独立した CLI command ではなく、workflow の最終 stage です。review を通過した report artifact は Factory の run state 領域に保存され、`status` の `report_path` から場所を確認できます。`report_path` があるだけで検査合格や候補昇格を意味しません。report の内容、全必須 check、independent review の verdict を読み戻してください。

各 stage は実行担当者とは別の reviewer と deterministic checks の結果を必要とします。`PASS` の根拠が確認できない結果、`FAIL`、`BLOCKED`、`未実行`、結果の欠落はすべて停止理由です。停止理由が解消されても、review/check の結果を読み戻すまでは完了扱いにしません。

## 変更候補の境界

Factory が作る差分は許可 path と一致する必要があります。self-host policy、runner launcher、plugin metadata、skills、CI、build 設定を候補自身から変更することはできません。独立 reviewer は候補差分、固定 base、生成 branch の tree、review/check の全証跡を反証的に確認します。candidate branch や report は昇格済みの成果ではありません。昇格条件とロールバック判断は [self-host migration 設計](self-host-migration.md) に従います。
