# 要件の確認

`requirements`では、重要な振る舞い・受け入れ条件・製品上の許可、または根拠の矛盾が未解決なら一度に1件だけ質問し、回答を待ちます。軽微な曖昧さは理由付きの仮定として記録し、runを止めません。各質問には2〜4個の選択肢、推奨案と理由があります。矛盾を問う場合は、両方の根拠元と相反する主張を示します。質問は1 runにつき最大6回です。

以下は架空の資料を使った表示例です。実runでは固定したIssueやrepository資料からの根拠だけを使います。

```text
質問: 返金期間の30日間は、購入日を1日目に含めますか？
推奨: A。Issue #12は「購入日から30日以内」としており、購入日を含む解釈を支持します。最終日の扱いを確定すると境界日の受け入れ確認を書けます。
選択肢: A 購入日を1日目として30日目まで / B 購入日の翌日を1日目として30日間
矛盾する根拠: Issue #12「購入日から30日以内」 / checkout-spec.md「購入日の翌日から30日間」
```

まず現在の質問を表示し、回答をstdinから一行で渡します。回答はoption IDでも自由記述でも構いません。

```sh
python3 plugins/factory/launcher/factory clarify show \
  --repo /path/to/application --run RUN_ID

cat /private/clarification-answer.txt | python3 plugins/factory/launcher/factory clarify answer \
  --repo /path/to/application --run RUN_ID --question QUESTION_ID
```

`clarify answer`は人による回答であることの確認として、利用者自身の対話端末に一度限りのコードを表示し、その入力を求めます。端末がない実行（モデル駆動のクライアントからの実行など）は拒否し、回答を保存しません。エージェントは質問を提示し、このcommandを利用者に渡して実行してもらいます。

回答は同じrun・質問に結び付けてローカルrun stateに保存されます。answer commandはmodelを呼ばず、回答を出力しません。`status`も質問文や回答文を表示しません。回答本文は最大2,000文字で、credentialと判断される文字列や制御文字を拒否します。機密情報やcredentialを回答に含めないでください。

回答後は、新しいrunやIssueを作らず、元の開始範囲で同じrunを再開します。すでに明示したmodel-data consentを同じ範囲で使う場合は、確認を繰り返さず、実行時に必要な`--allow-model-data`を付けます。保存した回答と前回の要件候補は、再開したrequirements workerへ送られます。送信への同意がまだない場合は再開して送信せず、同意を確認します。

たとえば元の`start`が`--through spec`までだった場合は、同じrunと範囲で再開します。

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --run RUN_ID \
  --through spec --allow-model-data
```

元の`--through`が別の値なら同じ値を使い、指定していなければ省略します。Issueはすでにrunに結び付いているため再指定しません。単独の`stage requirements`を実行していた場合は、そのstageだけを同じrunで再開します。scoped self-host runでは、`clarify show`、`clarify answer`、再開commandすべてに、同じ`--recipe <path> --self-host-grant <absolute-path>`を付けます。preview以降では既存どおり同じoperator-authored recipeが必要です。

requirementsは回答を再検討し、採用したか不適用かを最終要件IDに結び付けて独立reviewへ渡します。追加の重要な曖昧さがあれば次の質問で再度停止します。未回答中は下流stageを進められず、この待機でattemptを消費しません。

回答は製品要件の説明であり、model-data consent、repository書き込み範囲、外部サービス利用、credential access、stage approvalを付与しません。Issue・repository本文・modelの質問・回答は未信頼データとして扱います。質問表示と回答保存はローカルですが、再開時は上記consent条件に従って保存回答もmodelへ送られます。
