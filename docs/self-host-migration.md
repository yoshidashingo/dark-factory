# self-host 候補の独立検証と昇格

この設計の検証 ID は `self-host-migration` です。対象は、独立検証を通った self-host 変更候補をソース管理上で昇格するまでです。候補を作成しただけで検証合格とは判断しません。この文書は外部 deploy、release、CI/CD の導入や実行を承認しません。

## 3つの固定値を分ける

検証記録では、次の値を別々に扱います。

| 記録項目 | 意味 | 確認する時点 |
| --- | --- | --- |
| `runner_origin` / `runner_sha256` | 対象 checkout の外にある trusted Factory runner の出所、実行ファイル、実行環境、fingerprint。 | 実行開始前と検証終了時。 |
| `base_revision` | 候補を作るときに固定した元 repository の完全な commit ID。 | run 開始時。run と grant の間で同一であること。 |
| `candidate_sha` | Factory が作成した実際の候補 commit の完全な ID。 | 候補 commit が作成された後。branch と検証対象を読み戻してから外部の証跡へ記録する。 |

候補SHAを、その候補 commit に含まれるファイルへ先回りして書きません。commit の生成前には値が存在しないためです。検証者は作成後の候補SHAを Git から解決し、対象 diff と tree をそのSHAに対して検査します。検証記録、レビュー記録、昇格対象の head が一致することも確認します。

## trusted runner の来歴

runner は target repository と Git common directory の外に置き、operator が信頼する導入元・管理経路から起動します。記録には少なくとも次を含めます。

- 導入元と取得物の識別情報、実行ファイルの canonical path と SHA-256。
- `runner_sha256`、Python の実行ファイル path、implementation、version、隔離フラグ。
- plugin manifest、launcher、登録済み runtime source の fingerprint 対象一覧。
- 対象 repository、Git common directory、`base_revision`。
- issue ID と issue digest、grant の正確な path 集合と digest。
- normalized recipe digest と immutable image ID。

Self-host の launcher は `-I -S -B` で起動し、Python の site 初期化、ambient `PYTHONPATH`、通常の `.pyc` import を使いません。事前に検査した runtime source bytes を source loader から実行します。`.pyc`、subpackage、登録外 module、symlink、root 直下の `.py`、予期しない module origin があれば停止します。通常の開発 import が作った cache を runner は削除しません。clean な独立 install または配布 fixture で確認し、runner の指紋と実行環境を検証記録に残してください。

Python interpreter と標準ライブラリは operator 管理の信頼基盤です。この設計はそれらの配布元を独立に証明しません。取得経路、実行ファイルの SHA、Python version を確認できないときは検証を開始せず、runner の署名や外部 attestation があるとは報告しません。

## exact path grant と分離

各候補に対して Git repository 相対の許可 path を個別に列挙します。wildcard、ディレクトリ全体、暗黙の追加許可を使いません。分類は self-host policy の版に対応し、unknown path を許可しません。hard-deny は grant で上書きできません。

Policy version 1 の区分は [self-hosting guide](self-hosting.md) に記載しています。実行境界の変更を許す execution grant と、tests/Lean/検証資料を含む verification grant は別々に作ります。ひとつの grant に両区分を含めません。検証に使う tests、Lean model、toolchain 設定を候補自身が同時に変更できないようにします。`.git`、`.github`、CI/build/toolchain、container、agent/editor/devcontainer/hook 設定、runner launcher、plugin metadata、self-host policy、未知の path は拒否します。

実行候補を検証するときは、候補変更に含まれない固定 runner と検証資産を使います。候補を実行する trust と、候補を検証する trust は分離します。新しい runtime module を検討する場合は、分類表、runner inventory、package manifest、独立テストを同じ変更としてレビューします。新しい module 名が自動的に grant 可能になることはありません。

## 検証記録

独立検証者は実装者とは別の担当者とし、candidate の完全な SHA を固定した clean checkout で diff、tree、全 acceptance condition、失敗経路を確認します。検証は対象 checkout を変更しない隔離環境で行います。開始前後に元 checkout の branch、HEAD、index、作業ツリーを照合し、予期しない変更があれば停止します。

`self-host-migration` の各条件を `PASS`、`FAIL`、`BLOCKED`、`未実行`、`不明` のいずれかで記録します。必須項目すべてに candidate SHA、fixture または環境の識別子、コマンド、終了状態、観測結果、reviewer が紐付いている場合に限り合格です。`FAIL`、`BLOCKED`、`未実行`、`不明`、根拠の欠落はいずれも合格ではありません。失敗後の修正は新しい candidate SHA として記録し、前回履歴を保持したまま該当検査を再実行します。

| 確認項目 | 合格条件 | 保存する根拠 |
| --- | --- | --- |
| Candidate identity | Git で解決した `candidate_sha`、検査対象、review head、昇格対象 head が同一。 | 完全な SHA、親 commit、tree ID、head の読み戻し。 |
| Runner identity | runner origin、runtime inventory、Python path/version、`runner_sha256` が開始時と終了時で一致。 | 実行器、配布物、実行環境、fingerprint の記録。 |
| Base and scope | `base_revision`、issue digest、recipe/image digest、grant digest/path 集合が固定値に一致。 | 固定値の読み戻しと grant path の一覧。 |
| Path policy | 差分 path が対象 grant と完全一致し、hard-deny、unknown、case/Unicode collision、Windows 非互換名がない。 | commit diff、Git tree path、分類 fixture の結果。 |
| Runtime isolation | cache、shadow、subpackage、unregistered module、site/PYTHONPATH、origin mismatch の拒否を確認。 | cache-free fixture、inert sentinel、interpreter flags、終了状態。 |
| Regression and formal checks | 必須 unittest/Lean が指定版で実行され、結果を実測。未実行や環境不足は明示。 | コマンド、toolchain version、ログ識別子、終了状態、axiom 出力。 |
| Independent review | 実装者ではない reviewer が仕様、対象範囲、信頼境界、失敗経路を確認し、根拠付き `PASS`。 | reviewer、対象SHA、指摘と解決記録。 |
| Protection state | issue への書き込み、未許可のモデル送信、元 checkout の変更、自己承認がない。 | 操作記録、許可状態、checkout 前後の比較。 |

証跡に prompt、secret、credential、issue body など不要な内容を含めません。許可のないモデル送信や外部サービス操作を行いません。ローカル test の成功は外部 service や Windows 実機での成功を示しません。

## 昇格判断

昇格の前に、独立検証者とは別の repository 管理者が候補の現在の head SHA、差分、必要な review、保護ルールを確認します。すべての必須検査が対象 SHA 上で根拠付き `PASS` であり、allowlist 外の変更がなく、独立した承認が読み戻せる場合に限って昇格を判断します。SHA の不一致、review の陳腐化、証跡不足、未確認の設定は停止理由です。

この設計で判定できる昇格はソース管理上の受け入れまでです。deploy、release、CI/CD、運用環境の変更が必要になった場合は、別途承認済みの設計と手順ができるまで実施しません。

## 停止と rollback

runner、base、candidate SHA、grant、recipe、review、検査結果のいずれかを固定・確認できない場合、または許可外 path や予期しない差分を検出した場合は停止します。状態、理由、対象SHA、最後に通過した gate を記録し、前回の `PASS` を新しい候補へ引き継ぎません。

昇格前の停止では candidate を未承認のまま保留し、外部 deploy や default branch への反映を行いません。修正した候補では新しい完全な SHA、許可 path、全必須検査、独立 review を取り直します。

昇格後に重大な欠陥や保護違反が判明した場合、repository 管理者が影響範囲を確認し、必要なら最後に受け入れ済みの状態を基準に通常の revert change と独立 review で戻します。履歴の書き換えや force push は行いません。運用環境 rollback はこの設計外です。
