# プロトタイプから本番への移行ガイド　演習

新しい演習フォルダーを Git 管理外に作り、そこへ ZIP を展開してください。既存の同名フォルダーには上書きしません。詳細は上位の README.md と検証記録を参照してください。これらの詳細ガイドは ZIP に含まれません。

## 最短の進め方

展開した field-master-lab を作業ディレクトリにします。
先に同梱の `candidate/logic.py` を読み、内容を確認してください。
`check_sample.py` は対象コードをホスト上で実行します。

```sh
python3 -B prototype/demo.py
python3 -B check_sample.py candidate
```

プロトタイプは取得した「入札戦略」「配信地域」だけを返します。現行の「1日の予算」が消える点を確認してください。candidate の検査では master が「1日の予算」「入札戦略」「配信地域」、review が「1日の予算」となり、3例と1,600組が一致します。

## 演習の流れ

1. prototype/logic.py と demo.py を読み、入力と出力を記録します。
2. knowledge.md で根拠、制約、仮ルール、未決事項を確認します。
3. draft.md の欄に要件と受け入れ条件を書きます。
4. issue.json と recipe.json を読み、変更対象と検査を確認します。
5. 移行先を用意し、上位ガイドに従って候補を生成・検証します。
6. 候補の差分と検査結果を人が確認します。
7. 本番配備の担当者、監視、切り戻し条件を計画します。

移行先は演習ルートに作成します。work が既にある場合は停止してください。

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

基準テストは2件成功します。Git の設定が不足していたらコミットを停止し、設定を確認してください。

## ファイルの役割

| ファイル | 用途 |
| --- | --- |
| prototype/ | 分析するプロトタイプ |
| field-master/ | 移行前の基準テストと参照コード |
| candidate/ | ローカルの移行後見本 |
| knowledge.md | 根拠と要件の対応 |
| draft.md | 要件を記入する練習 |
| issue.json | 架空の変更依頼 |
| recipe.json | 運用者が確認する検査条件 |
| check_sample.py | 指定ディレクトリの logic.py を検査 |
| test_check_sample.py | 検査が誤った実装を拒否することを確認 |

```sh
python3 -B check_sample.py work
python3 -B -m unittest test_check_sample
```

変更前の work は検査に失敗します。candidate は見本であり、生成した候補は差分を読み、承認済みレシピの隔離環境で検査してください。
未知の候補を `check_sample.py` に渡さないでください。

## 安全上の注意

モデル実行前に送信先と送信内容を確認し、明示的に同意してください。顧客情報、実データ、秘密情報は入力しません。検査失敗、未決事項、承認不足では停止します。配備と運用判断は移行先の責任者が行います。Factory の詳しいコマンドは上位ガイドを参照してください。
