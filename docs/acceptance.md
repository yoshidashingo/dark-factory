# 受け入れ仕様

本書は `AGENTS.md` の作業範囲・信頼境界を引き継ぎ、Codex marketplace から導入できる可搬な factory plugin と CLI を受け入れる条件を定める。CLI は `start`、直接実行できる `stage`、`issue`、`status`、`graph query`、`serve` を提供する。各 F-ID は実装の静的検査と実行可能な受け入れ確認に対応させ、テスト用スクリプトのファイル名は実装時に決める。

## 判定とレビュー

各結果は `PASS`、`FAIL`、`BLOCKED`、`未実行` のいずれかとし、未実行・BLOCKED を合格に数えない。証跡には対象コミット、環境と CLI、要求設定と応答で確認できた設定、実行コマンドまたは操作手順、fixture／スナップショット識別子、終了状態、観測結果、レビュアー、制限事項を記録し、秘密を含めない。

製品の build/release gate は、実装者と別の Red Team レビュアーが仕様、対象範囲、信頼境界、失敗経路、全 F-ID のテスト証跡を反証的に確認する。利用時は各 runtime stage の実行者と別のレビュアーがその stage の差分、根拠、テストを確認する。どちらも根拠付き PASS が次の gate の条件であり、自己承認は不可。失敗・曖昧さは停止状態と診断を記録する。再試行は失敗履歴を保持して新しい試行として追跡し、承認 gate を飛ばさず、重複コミットを作らない。

## 機能受け入れ条件

| ID | 実行・観測する合格条件 | 不合格時の診断 |
|---|---|---|
| F01 | 配布物を空の `CODEX_HOME` にインストールし、実際の Codex CLI で plugin が認識され実行可能である。絶対パスや開発者固有設定なしで別 checkout に導入できる。 | package 内容、導入手順、検出された plugin と CLI の証跡を分けて記録する。 |
| F02 | CLI の `start` が新しい run と初期状態を作り、識別子と状態を返す。無効な入力は非ゼロ終了し、run や Git に副作用を残さない。 | 入力、終了状態、副作用の有無を記録する。 |
| F03 | `stage` を直接起動できる。成果 branch は固定した base の正しい descendant で、その内容がレビュー対象の edit artifact と一致する。clone／worktree、一時 index、immutable snapshot export 等の方式は問わず、元 checkout の branch・index・作業ツリーを変えない。graph の専用スナップショットの自動ステージは F06 の条件に従う。 | base との系譜、artifact と branch 内容、元 checkout の前後状態を照合する。 |
| F04 | `issue` は指定された正確な GitHub issue の読み取り、またはローカル fixture を使う。issue が未指定・未発見・曖昧・取得不能なら graph を停止状態にし、生成や下流 stage に進まない。GitHub への書き込みは行わない。 | 入力識別子、取得元、状態遷移、外部書き込みの有無を記録する。fixture 成功を GitHub 接続成功と扱わない。 |
| F05 | `status` は対象 run の現在状態、停止 gate、stage、試行、関連コミットを示す。存在しない ID は明示的なエラーとなる。 | 問い合わせ ID と状態ストアの根拠を照合する。 |
| F06 | `graph query` は source graph の根拠関係を返し、固定 revision、Git にコミット済みの path、該当する場合は行番号を示す。run の issue・review・test 証跡は `status` と report で追跡する。run 証跡の source graph への事後取り込みは必須にしない。未コミット内容を確定根拠としない。承認済み graph は `.dark-factory/graphs/graph.json` のアプリ単位の安定したメタデータ JSON に出力し、このファイルだけを自動ステージする。SQLite を正本として保持し、commit・push は自動実行しない。内容が同じ場合は差分を作らず、既存のユーザー変更やステージを保護する。 | graph の参照先を固定 revision と照合し、run 証跡は `status`／report と別に照合する。 |
| F07 | state gate は実装の承認前に preview／deploy を許さない。deploy 後に実施する必要がある検証は deploy 後に実行し、必須検証がすべて PASS するまで最終成功・レビュアーへの公開を許さない。失敗を理由と履歴付きで停止状態に残し、再試行でも gate を飛ばさず、二重実行で成果を重複コミットしない。 | 実装承認前の拒否、deploy 前後の検証順、公開 gate、失敗・再試行・コミット数を照合する。 |
| F08 | build/release reviewer と runtime stage reviewer は別の役割・証跡として識別できる。runtime reviewer は自身が生成していない対象差分と対応証跡を確認し、FAIL／不在なら後続へ進めない。 | 実行者・レビュアー、対象 revision、判定、gate 結果を追跡する。 |
| F09 | `serve` のレビュー環境はローカル container とし、operator recipe が再現できる。配備元は gate で確認した branch snapshot と一致し、対象は read-only、secret なし、egress 制限付きで、ローカル HTTP health を確認できる。 | 配備 revision と確認済み snapshot、mount 権限、secret 検査、egress 拒否、health 応答、停止・破棄手順を記録する。 |
| F10 | 静的検査と F01–F13 ごとの受け入れテストがあり、正常系・境界・失敗系を確認する。防御的テストには、悪意ある issue／fixture 入力、パス逸脱、branch 衝突、レビュー拒否、再試行重複、秘密混入、egress を含める。 | F-ID ごとに検査、期待値、実測値、失敗診断を対応づけ、未実行を明示する。 |
| F11 | Lean が適する scoped property を選び、正常モデルの真の証明、条件を破る意味のある mutant での証明失敗、同じ性質に対応する実装の runtime check を示す。適さない場合は実現可能性と理由を記録する。 | property、仮定、証明または不適用理由、mutant 結果、runtime test をひとまとまりに記録する。 |
| F12 | deterministic local fixture による全体 E2E を通し、代表シナリオを実際の Codex CLI と Factory が指定するモデル（[対応表](runtime-controls.md#agent-runtime)）で public または local synthetic data に対して実行する。終了 report は要約、branch、ローカル review URL、各テスト、未確認事項を含む。GitHub 書き込みはゼロとし、fixture のみで実証した GitHub 統合などは未検証と明記する。要求した CLI 設定と応答で観測した設定を分け、観測できない内部設定や未実行統合を証明済みと主張しない。 | run の再現手順、実行証跡、レポートを照合し、実証済み・未検証の境界と外部副作用の有無を報告する。 |
| F13 | 実 GitHub issue と origin が一致する場合、requirements 以降の各承認済み stage で issue の構造化メタデータを `.dark-factory/issues/issue-<number>.json` に自動ステージする。要件、基準、チェック、実装パス、リスク、検証結果と commit、snapshot_digest、recipe_digest を承認済み範囲で保持する。既存 run の部分承認も明示 materialize で出力できる。承認済み知識の構造化カタログは `.dark-factory/knowledge/system-<sha256>.json` に保持し、無効化も反映する。SQLite と承認記録を正本とし、生成物に生の issue、ログ、モデル情報、レビュー情報、URL を含めない。部分ステージ保護、生成物除外、競合停止、再実行時の差分なしを検証する。`assets show` は committed HEAD の graph・issue・system を非公開ストアなしで参照し、承認権限を付与しない。新しい clone で既存カタログを保持して承認済み情報を追加できる。自動 commit・push は行わない。 | 一時 Git リポジトリで承認境界、origin 不一致、生成内容と index、無効化、失敗経路を照合する。 |

F01 の導入確認、F12 の fixture E2E、代表的な Codex CLI 実行は別々に記録する。公開 issue を使う場合も正確な issue の読み取りに限定する。GitHub への作成・更新・コメント・close 等は受け入れ試験の対象外である。
