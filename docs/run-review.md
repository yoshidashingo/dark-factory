# runの振り返り

1件のrunについて、人が行った操作、最初に期待から外れた箇所、次に生かす改善候補をローカルに記録します。どの記録も承認、検査、再試行の判定には使いません。データは対象リポジトリの本体worktreeの `codekb/state/.git/` に保存します。

## 人の操作の記録

```bash
factory interventions show --repo /path/to/repo --run RUN_ID
factory interventions stop --repo /path/to/repo --run RUN_ID
factory interventions take-over --repo /path/to/repo --run RUN_ID
```

`show` は、完了を確認できた操作を次の5種類に分けて数えます。

| 種類 | 数える操作 |
| --- | --- |
| `planned_approval` | `approval approve`、`expectations approve` の完了 |
| `added_information` | `clarify answer`、`issue-release`、`--retry-reason independent_evidence_added` での再試行 |
| `correction` | `--retry-reason review_feedback_applied` での再試行 |
| `stop` | `interventions stop`、`queue abandon` |
| `take_over` | `interventions take-over` |

- 各記録は、run、工程、試行、時刻、根拠のIDまたはdigestを持ちます。試行がまだない場合、`attempt` は `null` です。人の名前、理由の文章、回答は保存しません。
- `stop` と `take-over` は、人が端末で確認コードを入力したときだけ記録します。判断を記録するだけで、プロセスの終了やゲートの変更は行いません。同じ進行位置で繰り返しても1件です。実行中の工程がある場合と、完了したrunでは拒否します。全工程が合格していても、必要な承認が残っている間は完了とせず、記録できます。
- 再試行の理由は実行者がオプションで申告した値です。端末での確認はないため、`assurance` を `declared_with_retry_reason` と表示します。
- BLOCK後の再試行の理由は、モデルを呼び出す前に記録します。候補を作る前に失敗、中断、質問で終わっても残ります。同じBLOCKに同じ理由で再試行を繰り返しても1件です。
- BLOCK後の再試行で理由の記録がなければ、`correction` と `added_information` を `partial` にします。古いrun、記録の書き込み失敗、理由を指定しない再試行が候補を作る前に失敗、中断、質問で終わった場合が該当します。
- 工程が拒否した再試行は数えず、計測漏れにもしません。候補ができても理由の指定がない場合と、候補がBLOCK済みの成果物と同じ場合が該当します。BLOCKのない再試行で指定した理由も数えません。
- 1回のコマンドで変更リスクと工程の両方を承認した場合は1件です。別々に承認した場合は2件です。承認済みの同じ対象を再び承認しても増えません。

`measured` は計測できた範囲を示します。

- `full`: runの開始から計測しています。`count` が0なら、該当する操作はありません。
- `partial`: 一部を計測できていません。分かる理由は `unmeasured` と `invalid_records` に出ます。
- `none`: 記録機能より前のrunです。`count` は0ではなく `null` です。

記録は操作の確定後に書きます。書き込みに失敗しても操作の結果は変わりません。`show` は操作自体が残した根拠と記録を照合し、記録のない操作を `unmeasured` に出します。`stop` と `take-over` はこの記録だけが根拠なので、確認を求める前に仮の行を書きます。書けなければ確認へ進みません。確認後の保存に失敗すると、コマンドがエラーになり、仮の行が `declaration_not_completed` として `unmeasured` に残ります。確認中にプロセスが強制終了した場合も同じ表示です。同じ進行位置で記録し直すと消えます。runが先へ進んだ後は消せないため、そのrunの該当する種類は `partial` のままです。確認中にrunが変わって記録を拒否した場合も、仮の行は残ります。

記録には署名がありません。読み取り時に、承認、回答、試行履歴など、runに残る根拠と照合し、合わない行は `invalid_records` に数えます。`stop` と `take-over` で照合できるのは、記録した時点までの試行履歴だけです。状態保存先に書き込める人が作った行は見分けられません。`terminal_confirmed` は記録の経路を示し、本人確認の証明ではありません。

中断、タイムアウト、理由を分類できない再試行は `not_counted` に分けます。Ctrl-C は、人の判断か端末の切断かを区別できないため停止に数えません。Issueの範囲やコメントの選択と、Factoryの外で行った作業は観測できません。`codekb save`、`domain apply`、`improvement decide`、`improvement applied` も人が端末で確認しますが、runではなくリポジトリに対する操作なので数えません。それぞれの保存先に記録が残ります。`scaffold --apply` の確認もリポジトリに対する操作なので数えません。作ったファイルのほかに記録は残りません。数えない操作は `not_observed` に示します。

## 終了時点の振り返り

```bash
factory retrospective create --repo /path/to/repo --run RUN_ID
factory retrospective show --repo /path/to/repo --run RUN_ID
factory retrospective show --repo /path/to/repo --run RUN_ID --id RETROSPECTIVE_ID
```

`create` は、完了したrun、BLOCK・失敗・中断で止まったrun、人が `interventions stop` で停止を記録したrunを対象にします。実行中、承認待ち、回答待ち、未着手の工程を残すrunは、理由コードを示して拒否します。runは読み取るだけで、変更しません。

- `end_point` は、保存済みの履歴と承認から計算した終了時点のIDです。再開して進むか、必要な承認や回答を記録すると別のIDになります。同じ内容の承認の繰り返しと、runの状態を変えない `issue-release` では、IDは変わりません。`show` の一覧は、どれが現在の終了時点かを示します。同じ内容を再び作っても1件です。同じ終了時点でも、後から人の操作が記録されると別の振り返りになります。
- `facts.first_divergence` は、確認できた最初のずれです。当時の期待、観測した結果、根拠のdigestを示します。順序は、同じ工程内の試行番号と、前の工程がすべて合格してから次の工程が始まるという規則で決めます。前の工程が合格する前に拒否された試行は順序が分かりません。それより前の可能性がある試行のうち、理由の記録がないものや順序が分からないものを `unknown_before` に並べ、`first_that_can_be_confirmed` と表示します。記録された時刻がこの順序と矛盾する場合は `clock_contradicts_order` を `true` にし、`confirmed` とは表示しません。どの試行にも理由が残っていなければ `undetermined` です。
- `reviewer_statements` と、`reason_code_source` が `reviewer_statement` の理由コードは、レビュアーの主張です。Factoryが確かめた事実ではありません。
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
- 文章は自分の言葉で書いてください。秘密情報らしい値と、元runが保存している次の文章からの40文字以上の引用は拒否します。Issueの題名と本文、BLOCKになった要件の候補文（`review-notes` が保持する候補を含む）、`requirements`・`spec`・`implement` の BLOCK の指摘、合格した要件定義と仕様、保存中の質問と回答です。IDやパスのように空白のないASCIIだけの値は照合しません。
- 次の引用は検出できません。レビュー本文（`requirements`・`spec`・`implement` の BLOCK の指摘を除き、runにはdigestだけが残ります）、BLOCKになった `implement` の変更案（リポジトリの変わらない行を含むため照合しません）、要件定義の合格後に消えた回答、要件定義以外でBLOCKになった候補、Issueのコメント、40文字未満の引用、言い換えです。保存されているはずの候補文を読めない場合は、登録と採用を拒否します。保留と棄却はでき、理由の文章は読める範囲とだけ照合します。元のrun自体を読めない場合、保留と棄却の理由は何とも照合しません。引用が含まれていても検出できないので、書いた人が確かめてください。

`decide` は `adopt`、`hold`、`reject` のいずれかを、人の端末での確認後に理由と共に保存します。`adopt` は通常の変更手順に進める判断です。テスト、知識、権限、ゲートは変わりません。採用後に根拠が変わるか消えると `adopted_but_out_of_date` になり、適用済みにはできません。現在の版を確認して登録し直してください。採用後に対象の版が変わると `adopted_target_changed` になります。採用した変更を取り込んだ後もこの状態になるので、`applied` で結び付けてください。別の変更だった場合は、登録し直してください。

`applied` は、変更を行わずに反映結果を照合します。Factoryが確かめるのは変更の経路と版だけで、内容が候補のとおりかは判定しません。候補と反映結果を端末に並べて示すので、人が変更を読み、候補を実現していると判断した場合だけ確認コードを入力してください。

- テスト追加案: 採用後に初めて実装を始めたrunが検証と必要な承認を終え、候補の版を基点に `change_paths` を変更し、その内容がHEADに入っていること。照合には `delivery receipt` と同じ検査を使うため、GitHub origin と検証済みsnapshotが必要です。BLOCKや失敗で終わった試行と、復旧元のrunの試行も、実装の開始に数えます。復旧元のrunを読めない場合と、開始時刻のない実装の試行が残っている場合は、`implementation_start_unknown` として拒否します。必要な承認の前に `implement` を実行して断られただけの試行にも時刻がありません。古い版が途中で失敗した実装を同じ形で保存していたため、両者を区別できません。この場合は、変更をHEADに取り込む前に、採用後の新しいrunで実装、検証、承認をやり直し、そのrunを `applied` に指定してください。すでに取り込んだ変更は、通常は適用済みとして記録できません。
- 知識修正案: 採用した版の直後の版が `domain apply` で承認されてコミット済みで、候補に示した版の原資料を根拠にしていること。承認には時刻がないため、採用の時点でこのリポジトリのbranch、reflog、indexにあった承認を記録し、その承認は拒否します。別のcloneで採用前に行われた承認は見分けられません。壊れた参照が1つでもあると過去の承認を確かめられないため、`knowledge_history_unreadable` として採用を拒否します。参照を直してからやり直してください。結果の `approval_order` は `not_in_this_repository_at_adoption` と表示し、採用後の承認だとは断定しません。

条件を満たさない場合や書き込みに失敗した場合は、適用済みにせず、以前の判断を残します。Factoryのrunを通さずに追加したテストは、適用済みと記録できません。
