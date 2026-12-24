# runの振り返り

1件のrunについて、人が行った操作、最初に期待から外れた箇所、次に生かす改善候補をローカルに記録します。どの記録も承認、検査、再試行の判定には使いません。データは対象リポジトリの Git common directory にある `dark-factory` 状態保存先に置き、外部へ送りません。

## 人の操作の記録

```bash
factory interventions show --repo /path/to/repo --run RUN_ID
factory interventions stop --repo /path/to/repo --run RUN_ID
factory interventions take-over --repo /path/to/repo --run RUN_ID
```

`show` は、完了を確認できた操作を次の5種類に分けて数えます。

| 種類 | 数える操作 |
| --- | --- |
| `planned_approval` | `approval approve` の完了 |
| `added_information` | `clarify answer`、`issue-release`、`--retry-reason independent_evidence_added` での再試行 |
| `correction` | `--retry-reason review_feedback_applied` での再試行 |
| `stop` | `interventions stop`、`queue abandon` |
| `take_over` | `interventions take-over` |

- 各記録は、run、工程、試行、時刻、根拠のIDまたはdigestを持ちます。試行がまだない場合、`attempt` は `null` です。人の名前、理由の文章、回答は保存しません。
- `stop` と `take-over` は、人が端末で確認コードを入力したときだけ記録します。判断を記録するだけで、プロセスの終了やゲートの変更は行いません。同じ進行位置で繰り返しても1件です。実行中の工程がある場合と、完了したrunでは拒否します。
- 再試行の理由は実行者がオプションで申告した値です。端末での確認はないため、`assurance` を `declared_with_retry_reason` と表示します。
- 1回のコマンドで変更リスクと工程の両方を承認した場合は1件です。別々に承認した場合は2件です。承認済みの同じ対象を再び承認しても増えません。

`measured` は計測できた範囲を示します。

- `full`: runの開始から計測しています。`count` が0なら、該当する操作はありません。
- `partial`: 一部を計測できていません。分かる理由は `unmeasured` と `invalid_records` に出ます。
- `none`: 記録機能より前のrunです。`count` は0ではなく `null` です。

記録は操作の確定後に書きます。書き込みに失敗しても操作の結果は変わりません。`show` は操作自体が残した根拠と記録を照合し、記録のない操作を `unmeasured` に出します。`stop` と `take-over` はこの記録だけが根拠なので、失敗するとコマンドがエラーになります。

中断、タイムアウト、理由を分類できない再試行は `not_counted` に分けます。Ctrl-C は、人の判断か端末の切断かを区別できないため停止に数えません。Issueの範囲やコメントの選択と、Factoryの外で行った作業は観測できません。

## 終了時点の振り返り

```bash
factory retrospective create --repo /path/to/repo --run RUN_ID
factory retrospective show --repo /path/to/repo --run RUN_ID
factory retrospective show --repo /path/to/repo --run RUN_ID --id RETROSPECTIVE_ID
```

`create` は、完了したrun、BLOCK・失敗・中断で止まったrun、人が `interventions stop` で停止を記録したrunを対象にします。実行中、承認待ち、回答待ち、未着手の工程を残すrunは、理由コードを示して拒否します。runは読み取るだけで、変更しません。

- `end_point` は、保存済みの履歴と承認から計算した終了時点のIDです。再開して進むと別のIDになります。`show` の一覧は、どれが現在の終了時点かを示します。同じ内容を再び作っても1件です。同じ終了時点でも、後から人の操作が記録されると別の振り返りになります。
- `facts.first_divergence` は、確認できた最初のずれです。当時の期待、観測した結果、根拠のdigestを示します。それより前に理由の記録がない試行があれば、`unknown_before` に並べます。どの試行にも理由が残っていなければ `undetermined` です。
- `facts.final_stop` は最後の停止です。最初のずれとの関係は、同じ出来事か、同じ工程の履歴が直接つながる場合だけ示します。それ以外は `not_established` です。
- `cause_hypotheses` は原因の仮説です。`confirmed` は常に `false` で、裏づけの種類と足りない証拠を付けます。レビューの記述だけで原因を確定することはありません。
- `facts.reusable_judgements` は、要件、受け入れ条件、合格した検査の対応と、それが成り立つ版です。記録が足りない場合は `needed_evidence` に示します。

出力はID、コード、digestだけです。レビュー本文、Issue本文、モデルの応答は写しません。要件の候補文が必要なときは、`read_locally` のコマンドで元の記録を読みます。digestは破損や取り違えを見つけるためのもので、同じOSユーザーによる作り替えを防ぐ署名ではありません。

## 改善候補

```bash
factory improvement propose --repo /path/to/repo < candidate.json
factory improvement list --repo /path/to/repo
factory improvement show --repo /path/to/repo --candidate CANDIDATE_ID
factory improvement decide --repo /path/to/repo --candidate CANDIDATE_ID --decision adopt --reason "理由"
factory improvement applied --repo /path/to/repo --candidate CANDIDATE_ID --run RUN_ID
factory improvement applied --repo /path/to/repo --candidate CANDIDATE_ID --knowledge-approval APPROVAL_DIGEST
```

候補は、テストの追加案か、承認済み知識の修正案です。runが読む知識、レシピ、先読みポリシーとは別の `improvements.sqlite3` に保存し、runはこのファイルを読みません。

```json
{
  "kind": "test_addition",
  "source": {"run_id": "RUN_ID", "stage": "verify", "attempt": 1, "retrospective_id": "RETROSPECTIVE_ID"},
  "target": {"paths": ["src/apply.py"], "change_paths": ["tests/test_apply.py"]},
  "change": "期限ちょうどの申込を検査に加える。",
  "reproduction": "期限と同じ時刻で申し込む。",
  "expected_result": "申込を拒否する。"
}
```

- `source` は保存済みの試行を指します。`retrospective_id` は省略できます。見つからない根拠では登録も採用もできません。
- テスト追加案の `paths` は検査対象、`change_paths` は追加または変更するファイルです。知識修正案の `target` は `{"knowledge_id": "...", "source_paths": ["原資料のパス"]}` です。Factory が HEAD での版を記録します。知識はコミット済みの版だけを使います。
- 根拠、内容、対象と版が同じなら同じ候補です。どれかが変われば別の候補になり、新しい判断が必要です。関係のないコミットでHEADだけが進んだ場合は同じ候補です。
- 文章は自分の言葉で書いてください。秘密情報らしい値と、元runのIssue本文、レビューの記録、保存中の回答からの40文字以上の引用は拒否します。要件定義が合格すると回答は状態保存先から消えるため、その後は照合できません。短い引用や言い換えも検出できません。

`decide` は `adopt`、`hold`、`reject` のいずれかを、人の端末での確認後に理由と共に保存します。`adopt` は通常の変更手順に進める判断です。テスト、知識、権限、ゲートは変わりません。採用後に根拠や対象の版が変わると `adopted_but_out_of_date` になり、適用済みにはできません。現在の版を確認して登録し直してください。

`applied` は、変更を行わずに反映結果を照合します。

- テスト追加案: 採用後に実装を始めたrunが検証と必要な承認を終え、候補の版を基点に `change_paths` を変更し、その内容がHEADに入っていること。照合には `delivery receipt` と同じ検査を使うため、GitHub origin と検証済みsnapshotが必要です。
- 知識修正案: 採用後に `domain apply` で承認した次の版がコミット済みで、候補に示した版の原資料を根拠にしていること。

条件を満たさない場合や書き込みに失敗した場合は、適用済みにせず、以前の判断を残します。Factoryのrunを通さずに追加したテストは、適用済みと記録できません。
