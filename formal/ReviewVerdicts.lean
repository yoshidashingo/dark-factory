inductive StopSource where
  | none
  | reviewerOnly
  | deterministicOnly
  | both
  deriving DecidableEq, Repr

def accepted (reviewerPass checksPass : Bool) : Bool := reviewerPass && checksPass

def vetoed (reviewerPass checksPass : Bool) : Bool := !(reviewerPass && checksPass)

def stopSource (reviewerPass checksPass : Bool) : StopSource :=
  match reviewerPass, checksPass with
  | true, true => .none
  | false, true => .reviewerOnly
  | true, false => .deterministicOnly
  | false, false => .both

theorem acceptance_is_conjunction (reviewerPass checksPass : Bool) :
    accepted reviewerPass checksPass = (reviewerPass && checksPass) := rfl

theorem veto_is_disjunction (reviewerPass checksPass : Bool) :
    vetoed reviewerPass checksPass = (!reviewerPass || !checksPass) := by
  cases reviewerPass <;> cases checksPass <;> rfl

theorem stop_source_classifies_each_case :
    (stopSource true true = .none) ∧
    (stopSource false true = .reviewerOnly) ∧
    (stopSource true false = .deterministicOnly) ∧
    (stopSource false false = .both) := by
  exact ⟨rfl, rfl, rfl, rfl⟩

def reviewerOnlyMutant (reviewerPass _checksPass : Bool) : Bool := reviewerPass

theorem reviewer_only_mutant_counterexample :
    reviewerOnlyMutant true false = true ∧ accepted true false = false := by
  exact ⟨rfl, rfl⟩

def recoveredGraphPass
    (freshReviewer allFeedbackCleared evidencePresent deterministicChecksPass : Bool) : Bool :=
  freshReviewer && allFeedbackCleared && evidencePresent && deterministicChecksPass

theorem recovered_graph_pass_requires_fresh_reviewer :
    recoveredGraphPass false true true true = false := rfl

theorem recovered_graph_pass_requires_all_feedback_cleared :
    recoveredGraphPass true false true true = false := rfl

theorem recovered_graph_pass_requires_evidence :
    recoveredGraphPass true true false true = false := rfl

theorem recovered_graph_pass_requires_deterministic_checks :
    recoveredGraphPass true true true false = false := rfl

inductive GraphFeedbackDisposition where
  | cleared
  | confirmed
  | unresolved
  deriving DecidableEq, Repr

def retainedOnGraphBlock (disposition : GraphFeedbackDisposition) : Bool :=
  match disposition with
  | .cleared => false
  | .confirmed => true
  | .unresolved => true

theorem graph_block_retains_confirmed_and_unresolved :
    retainedOnGraphBlock .confirmed = true ∧
    retainedOnGraphBlock .unresolved = true ∧
    retainedOnGraphBlock .cleared = false := by
  decide

/-
Retry reviews after an independent-reviewer BLOCK (workflow `_prior_block_obligation`
and `_validate_prior_block_resolution`). When an earlier reviewer BLOCK exists, a retry
PASS is accepted only if the reviewer's dispositions match the carried obligation IDs,
the prior BLOCK is resolved, every prior feedback ID is cleared, and the ordinary
reviewer/deterministic conjunction holds. This models only the decision; reading the
obligation from durable history is a runtime responsibility.
-/
inductive PriorBlockDisposition where
  | resolved
  | unresolved
  deriving DecidableEq, Repr

def priorBlockResolved : PriorBlockDisposition → Bool
  | .resolved => true
  | .unresolved => false

def feedbackCleared : GraphFeedbackDisposition → Bool
  | .cleared => true
  | .confirmed => false
  | .unresolved => false

def allPriorFeedbackCleared (dispositions : List GraphFeedbackDisposition) : Bool :=
  dispositions.all feedbackCleared

def retryPassAccepted
    (priorBlockExists : Bool)
    (resolution : PriorBlockDisposition)
    (dispositions : List GraphFeedbackDisposition)
    (dispositionsMatchObligation reviewerPass checksPass : Bool) : Bool :=
  accepted reviewerPass checksPass &&
    (!priorBlockExists ||
      (dispositionsMatchObligation &&
        (priorBlockResolved resolution && allPriorFeedbackCleared dispositions)))

theorem retry_pass_requires_resolved_prior_block
    (dispositions : List GraphFeedbackDisposition) (dispositionsMatch : Bool) :
    retryPassAccepted true .unresolved dispositions dispositionsMatch true true = false := by
  cases dispositionsMatch <;> rfl

theorem retry_pass_requires_every_prior_feedback_cleared
    (before after : List GraphFeedbackDisposition) (open_ : GraphFeedbackDisposition)
    (notCleared : feedbackCleared open_ = false) :
    retryPassAccepted true .resolved (before ++ open_ :: after) true true true = false := by
  induction before with
  | nil =>
      simp [retryPassAccepted, accepted, priorBlockResolved, allPriorFeedbackCleared,
        notCleared]
  | cons head tail ih =>
      cases head <;>
        simp_all [retryPassAccepted, accepted, priorBlockResolved, allPriorFeedbackCleared,
          feedbackCleared]

theorem retry_pass_requires_matching_dispositions
    (resolution : PriorBlockDisposition) (dispositions : List GraphFeedbackDisposition) :
    retryPassAccepted true resolution dispositions false true true = false := rfl

theorem retry_pass_still_requires_deterministic_checks
    (priorBlockExists : Bool) (resolution : PriorBlockDisposition)
    (dispositions : List GraphFeedbackDisposition) (dispositionsMatch : Bool) :
    retryPassAccepted priorBlockExists resolution dispositions dispositionsMatch true false =
      false := rfl

theorem retry_without_prior_block_keeps_ordinary_acceptance
    (resolution : PriorBlockDisposition) (dispositions : List GraphFeedbackDisposition)
    (dispositionsMatch reviewerPass checksPass : Bool) :
    retryPassAccepted false resolution dispositions dispositionsMatch reviewerPass checksPass =
      accepted reviewerPass checksPass := by
  cases reviewerPass <;> cases checksPass <;> rfl

theorem retry_pass_with_resolved_and_cleared_prior_block_is_accepted :
    retryPassAccepted true .resolved [.cleared, .cleared] true true true = true := rfl

#print axioms acceptance_is_conjunction
#print axioms veto_is_disjunction
#print axioms stop_source_classifies_each_case
#print axioms reviewer_only_mutant_counterexample
#print axioms recovered_graph_pass_requires_fresh_reviewer
#print axioms recovered_graph_pass_requires_all_feedback_cleared
#print axioms recovered_graph_pass_requires_evidence
#print axioms recovered_graph_pass_requires_deterministic_checks
#print axioms graph_block_retains_confirmed_and_unresolved
#print axioms retry_pass_requires_resolved_prior_block
#print axioms retry_pass_requires_every_prior_feedback_cleared
#print axioms retry_pass_requires_matching_dispositions
#print axioms retry_pass_still_requires_deterministic_checks
#print axioms retry_without_prior_block_keeps_ordinary_acceptance
#print axioms retry_pass_with_resolved_and_cleared_prior_block_is_accepted
