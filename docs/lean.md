# Factory の Lean 検証

`formal/` は依存取得なしの Lake プロジェクトです。`lake build` の既定 target は `OrderModel`、`OrderInvariant`、`RecipeApproval`、`ReviewVerdicts`、`SelfHostPolicy`、`StageGate`、`BusinessRules`、`ChangeRisk` をすべて検証します。バージョンは [`formal/lean-toolchain`](../formal/lean-toolchain) の Lean 4.31.0 に固定しています。Lakefile と既存の Lean pilot を含むため、外部 package は使いません。

## 再現

`FACTORY_LEAN` に Lean 4.31.0 を指定すると、テストは同じ `bin` にある `lake` のバージョンも確認します。テストは Lean project を一時ディレクトリへコピーし、そのコピーで `lake build` を行います。Lean と Lake が見つからない既定の unittest 実行では Lean ケースを skip します。`FACTORY_LEAN` を指定したのに実行できない場合や、版が違う場合は失敗です。

```sh
FACTORY_LEAN=/absolute/path/to/lean-4.31.0/bin/lean \
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory:tests \
/opt/homebrew/bin/python3.14 -W error::ResourceWarning -m unittest \
  tests.test_lean tests.test_recipe_approval.RecipeApprovalLeanTests
```

固定したローカル版 Lean 4.31.0 の絶対パスを `FACTORY_LEAN` に指定してください。PATH 上の Lean を使う場合は `command -v lean` で場所を確認し、その絶対パスを設定します。

独立に build 出力を再取得する場合も、リポジトリ内へ `.lake/` を作らず一時コピーを使います。

```sh
FACTORY_LEAN=/path/to/lean-4.31.0/bin/lean
FACTORY_LAKE="${FACTORY_LEAN%/lean}/lake"
FORMAL_TMP="$(mktemp -d)"
cp formal/*.lean formal/lakefile.toml formal/lean-toolchain "$FORMAL_TMP/"
(cd "$FORMAL_TMP" && "$FACTORY_LAKE" build)
rm -rf "$FORMAL_TMP"
```

## 検証対象と実装境界

- [`StageGate.lean`](../formal/StageGate.lean) は、`verify` に入るには先行する6段階すべてに PASS 承認があること、3回の段階ごとの試行上限、過去に BLOCK した digest の再 PASS 拒否をモデル化します。#21 では、直前の `Store` 呼び出しが `model_timeout` を記録した場合だけ、自動再試行を認めます。再試行用の番号は、呼び出し側が期待する試行番号と保存済みの最新の失敗試行番号の両方に一致し、試行数が3回未満である必要があります。Leanではこの条件を `Option Nat` で表します。再試行用の番号がタイムアウトをcommitした同じ `Store` 呼び出しから発行されること、SQLite transaction とプロセス間の競合はLeanの外でruntimeが保証します。#72 の追加証拠による再考は、最初の `analyze` 試行内で、終端 BLOCK の保存前に、新しい独立 session で1回だけ認めます。その再考は試行数を増やしません。さらに `Factory.SymbolReferenceProjection` は graph stage の resource cap 後に参照 target を射影します。保持された target は同じ ID のまま残り、集合にない non-null target は `None` になって Python 側で `unresolved` にします。元から target が `None` の ambiguous/dynamic/unresolved 参照は分類を変えません。`tests/test_lean.py` は本番の純粋関数 `_retained_symbol_target` に対して保持・除外・未解決の小さなベクトルを照合し、保持集合にない target を通す意味的 mutant が元の定理を壊すことも確認します。上限の選択と計数、AST解析、reference classification、完全な symbol graph の検証はモデル外です。この証明だけでは resource cap の全実装を検証しません。
- [`SelfHostPolicy.lean`](../formal/SelfHostPolicy.lean) は、完全な固定 scope と exact path の一致、空・unknown・hard-denied path の拒否、`execution` と `verification` を同じ grant に含めないことを検証します。[`self_host_policy_vectors.json`](../formal/self_host_policy_vectors.json) の分類結果と `hard_denied` 値を Python テストが実 `classify_self_host_path`、`hard_denied_path`、`_validate_path` で確認し、同じ path 文字列と判定値を Lean に読み込んで全分類・grant set・単一路の認可をコンパイル時に照合します。NFC/casefold/無視文字/Windows short-name 処理の実装、Git index、ファイルシステムは Lean モデルの外側です。
- [`RecipeApproval.lean`](../formal/RecipeApproval.lean) は preview が有効な recipe digest と完全一致することを形式化します。[`ReviewVerdicts.lean`](../formal/ReviewVerdicts.lean) は deterministic check の veto を reviewer の PASS が上書きできないことに加え、矛盾した graph PASS の回復に新しいreviewer、全指摘の `cleared`、個別根拠、決定的checkのPASSが必要なこと、BLOCKでは `confirmed` / `unresolved` を保持することをモデル化します。`tests/test_lean.py` は各条件を外す意味的 mutant が元の定理を破ることを確認します。実際のreviewer session、候補・registryへの束縛、保存と再開、応答schemaは Lean の外側で `tests/test_workflow.py` が検査します。
- [`BusinessRules.lean`](../formal/BusinessRules.lean) は `Int` で単一イベントの minor-unit predicate をモデル化します。有効な bounds のもとで受理される条件が `0 ≤ amount ∧ amount ≤ limit` と同値であること、受理値が `0 ≤ amount ≤ limit ≤ maximum ≤ 2,147,483,647` を満たすこと、任意の ledger・値・predicate について拒否時に ledger と合計が不変であることを証明します。空の ledger から cap 超過、負値、maximum 超過、符号付き32-bit 上限を超える predicate を試します。`tests/test_lean.py` は同じ cap 比較を実際の Python `_expected` でも実行し、`<=` を `>=` に変えた mutant がこの性質を破ることを確認します。Python の `type(amount) is int` と I/O 境界は Lean の `Int` モデルの外側です。
- [`ChangeRisk.lean`](../formal/ChangeRisk.lean) は既存ゲートを維持した上で、未回答の clarification 中は仕様作成と後続進行を止めること、回答だけでは high-risk の明示承認にならないこと、medium 以上は完全に対応付いた regression check が実際に PASS すること、high/unknown は独立した2件の PASS と人の承認・rollback plan を要することを表します。未解決 coverage は承認済み unknown report でも後続進行を止めます。`tests/test_lean.py` は各条件を落とす意味的 mutant を、元の定理を変えずに build して失敗することを確認します。値の束縛、実行結果、digest と履歴は Lean モデルの外側で、Python の runtime テストが検査します。
- `Store` の SQLite、lease とプロセス間競合、digest の実計算、Docker、Git、外部プロセスは形式モデルに含めません。対応する runtime 検査は `tests/test_state.py`、`tests/test_analysis_evidence_retry.py`、`tests/test_workflow.py`、`tests/test_self_host_policy.py` です。Lean 証明だけでこれらの実装が正しいとは判定しません。

`tests/test_lean.py` は正常 project を実際に build し、shared vector 用に生成した Lean theorem 群も同じ Lake 環境でコンパイルします。#21 の durable ordinal 条件を外した場合を含め、意味のある一箇所の mutant で、それぞれの元の対象定理が失敗することも確認します。モデルの構文エラー、import error、ツール不足は mutant の証拠に数えません。

## 形式化しなかった判定と理由

次の判定は、新しいLeanモデルにせず、実装を直接動かすテストで確かめます。

| 対象 | 理由 | テスト |
|---|---|---|
| 所要時間やCodeKBの利用記録が変わっても、同じ成果物と扱うこと（#76、#96） | 「一度BLOCKしたdigestはPASSにできない」という性質は `StageGate.lean` の `blocked_digest_cannot_be_passed` にあります。直した誤りは、何をdigestに含めるかというJSONの計算にあり、モデルの範囲外です。 | `tests/test_workflow.py`、`tests/test_codekb_draft.py` |
| 条件ごとの確認状況と、実装前に決めた期待値（#110、#111） | 誤りが起きやすいのは、検査の出力の読み取り、別のrunの探索、保存済み記録の照合です。どれも入出力であり、残る論理は数個の等値比較です。 | `tests/test_conditions.py`、`tests/test_expectations.py` |
| 分割した子Issueの完了判定と、知識の照会（#113、#117） | 正しさは、Git、レシート、ソース解析から集めた事実に依存します。集めた後の判定は「すべて満たす」の論理積で、モデルにしても、取りこぼした事実は見つかりません。 | `tests/test_split_trace.py`、`tests/test_knowledge_trace.py` |
| 介入の記録、振り返り、改善候補（#114、#115、#116） | どのゲートにも影響しない記録と表示です。 | `tests/test_interventions.py`、`tests/test_retrospective.py`、`tests/test_improvements.py` |

これらのテストには仕様違反の入力を含めています。開発時には判定を一つずつ外し、テストが失敗することも確かめました。

## 測定した `#print axioms` 出力

固定ローカル版 Lean 4.31.0 / Lake 5.0.0-src+68218e8 で、一時コピーの既定 `lake build` を実行しました。終了コードは 0、default target は10 job成功でした。選択定理の実測出力は以下です。

| 定理 | Lean の出力 |
|---|---|
| `preview_requires_same_valid_digest` | `depends on axioms: [propext]` |
| `missing_spec_digest_denies_preview` | `depends on axioms: [propext]` |
| `missing_current_digest_denies_preview` | `depends on axioms: [propext]` |
| `acceptance_is_conjunction` | `does not depend on any axioms` |
| `veto_is_disjunction` | `does not depend on any axioms` |
| `stop_source_classifies_each_case` | `does not depend on any axioms` |
| `reviewer_only_mutant_counterexample` | `does not depend on any axioms` |
| `recovered_graph_pass_requires_fresh_reviewer` | `does not depend on any axioms` |
| `recovered_graph_pass_requires_all_feedback_cleared` | `does not depend on any axioms` |
| `recovered_graph_pass_requires_evidence` | `does not depend on any axioms` |
| `recovered_graph_pass_requires_deterministic_checks` | `does not depend on any axioms` |
| `graph_block_retains_confirmed_and_unresolved` | `does not depend on any axioms` |
| `retry_pass_requires_resolved_prior_block` | `does not depend on any axioms` |
| `retry_pass_requires_every_prior_feedback_cleared` | `depends on axioms: [propext]` |
| `retry_pass_requires_matching_dispositions` | `does not depend on any axioms` |
| `retry_pass_still_requires_deterministic_checks` | `does not depend on any axioms` |
| `retry_without_prior_block_keeps_ordinary_acceptance` | `does not depend on any axioms` |
| `retry_pass_with_resolved_and_cleared_prior_block_is_accepted` | `does not depend on any axioms` |
| `Factory.BusinessRules.accepted_amount_within_approved_bounds` | `does not depend on any axioms` |
| `Factory.BusinessRules.equality_at_limit_is_accepted` | `does not depend on any axioms` |
| `Factory.BusinessRules.cap_exceeded_is_rejected_and_unchanged` | `does not depend on any axioms` |
| `Factory.BusinessRules.negative_amount_is_rejected_and_unchanged` | `does not depend on any axioms` |
| `Factory.BusinessRules.amount_above_domain_is_rejected_and_unchanged` | `does not depend on any axioms` |
| `Factory.BusinessRules.maximum_above_signed_32bit_is_rejected_and_unchanged` | `does not depend on any axioms` |
| `Factory.BusinessRules.acceptance_iff_nonnegative_and_at_most_limit` | `depends on axioms: [propext]` |
| `Factory.BusinessRules.rejection_preserves_ledger_and_total` | `depends on axioms: [propext]` |
| `Factory.ChangeRisk.pending_clarification_blocks_spec` | `does not depend on any axioms` |
| `Factory.ChangeRisk.pending_clarification_blocks_progress` | `does not depend on any axioms` |
| `Factory.ChangeRisk.prior_gates_remain_required_for_spec` | `does not depend on any axioms` |
| `Factory.ChangeRisk.answer_alone_does_not_approve_high_risk` | `does not depend on any axioms` |
| `Factory.ChangeRisk.medium_requires_mapped_regression_pass` | `does not depend on any axioms` |
| `Factory.ChangeRisk.medium_requires_a_complete_regression_mapping` | `does not depend on any axioms` |
| `Factory.ChangeRisk.high_requires_two_independent_passes` | `does not depend on any axioms` |
| `Factory.ChangeRisk.high_requires_both_risk_reviews_to_pass` | `does not depend on any axioms` |
| `Factory.ChangeRisk.high_requires_distinct_risk_reviewers` | `does not depend on any axioms` |
| `Factory.ChangeRisk.unknown_requires_two_independent_passes` | `does not depend on any axioms` |
| `Factory.ChangeRisk.high_requires_human_approval` | `does not depend on any axioms` |
| `Factory.ChangeRisk.high_requires_a_rollback_plan` | `does not depend on any axioms` |
| `Factory.ChangeRisk.unresolved_coverage_blocks_even_approved_unknown_risk` | `does not depend on any axioms` |
| `Factory.ChangeRisk.unresolved_coverage_always_blocks_progress` | `depends on axioms: [propext]` |
| `Factory.ChangeRisk.prior_gates_remain_required_for_progress` | `depends on axioms: [propext]` |
| `Factory.SymbolReferenceProjection.retained_target_projection_iff_membership` | `depends on axioms: [propext]` |
| `Factory.SymbolReferenceProjection.none_target_stays_none` | `does not depend on any axioms` |
| `Factory.SymbolReferenceProjection.omitted_target_is_not_projected` | `does not depend on any axioms` |
| `verify_requires_all_predecessor_approvals` | `depends on axioms: [propext]` |
| `verify_refuses_missing_predecessor_approval` | `does not depend on any axioms` |
| `exhausted_attempt_budget_refuses_next_attempt` | `does not depend on any axioms` |
| `automatic_retry_accepts_fresh_failed_timeout_receipt` | `does not depend on any axioms` |
| `automatic_retry_requires_matching_receipt_ordinal` | `does not depend on any axioms` |
| `automatic_retry_requires_latest_persisted_timeout_ordinal` | `does not depend on any axioms` |
| `automatic_retry_refuses_non_timeout_failure` | `does not depend on any axioms` |
| `automatic_retry_refuses_exhausted_stage_budget` | `does not depend on any axioms` |
| `automatic_retry_refuses_zero_attempt_ordinal` | `does not depend on any axioms` |
| `blocked_digest_cannot_be_passed` | `does not depend on any axioms` |
| `issue_72_supplemental_review_is_allowed_in_initial_attempt` | `does not depend on any axioms` |
| `hard_deny_overrides_a_matching_grant` | `does not depend on any axioms` |
| `unknown_paths_are_not_grantable` | `does not depend on any axioms` |
| `execution_and_verification_cannot_share_a_grant` | `does not depend on any axioms` |
| `authorization_requires_exact_scope_and_path` | `depends on axioms: [propext]` |
| `changed_pinned_scope_is_denied` | `depends on axioms: [propext]` |
| `cancelled_event_is_rejected` | `does not depend on any axioms` |

Lean's `propext` dependence on the listed Boolean/digest implication proofs is recorded as output; the project adds no custom axiom or `sorry`. Build and mutant checks are local-only and do not invoke GitHub or a hosted CI service.
