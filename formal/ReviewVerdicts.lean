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

inductive ReviewStage where
  | requirements
  | other
  deriving DecidableEq, Repr

inductive ReviewVerdict where
  | pass
  | block
  deriving DecidableEq, Repr

inductive ReviewStopSource where
  | reviewerOnly
  | deterministicOnly
  | both
  deriving DecidableEq, Repr

inductive ReviewReason where
  | requirementMismatch
  | other
  deriving DecidableEq, Repr

structure RequirementsReview where
  stage : ReviewStage
  verdict : ReviewVerdict
  stopSource : ReviewStopSource
  reason : ReviewReason
  checksPass : Bool
  deriving DecidableEq, Repr

/-- Only a requirements-stage reviewer-only mismatch BLOCK may expose repair pointers. -/
def isRequirementsMismatchBlock (review : RequirementsReview) : Prop :=
  review.stage = .requirements ∧
  review.verdict = .block ∧
  review.stopSource = .reviewerOnly ∧
  review.reason = .requirementMismatch ∧
  review.checksPass = true

structure ReviewBinding where
  attempt : Nat
  candidateDigest : Nat
  reviewDigest : Nat
  inputDigest : Nat
  evidenceCatalogDigest : Nat
  deriving DecidableEq, Repr

/-- A record is bound to one attempt, candidate, review, approved input, and evidence catalog. -/
def sameReviewBinding (recordBinding expected : ReviewBinding) : Prop :=
  recordBinding = expected

structure PrivateEvidenceRecord where
  binding : ReviewBinding
  privateStorageValid : Bool
  recordIntegrityValid : Bool
  candidateRowsDigestValid : Bool
  deriving DecidableEq, Repr

def validPrivateEvidenceRecord (record : PrivateEvidenceRecord) : Prop :=
  record.privateStorageValid = true ∧
  record.recordIntegrityValid = true ∧
  record.candidateRowsDigestValid = true

/-- Pointer eligibility is read-only and requires the exact blocked review and private record. -/
def evidencePointerAllowed
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord) : Prop :=
  (isRequirementsMismatchBlock review ∧ sameReviewBinding record.binding expected) ∧
  validPrivateEvidenceRecord record

structure ApprovedRetryInputs where
  explicitlyApproved : Bool
  inputDigest : Nat
  evidenceCatalogDigest : Nat
  deriving DecidableEq, Repr

def retryInputsMatch
    (expected : ReviewBinding)
    (approved : ApprovedRetryInputs) : Prop :=
  approved.explicitlyApproved = true ∧
  approved.inputDigest = expected.inputDigest ∧
  approved.evidenceCatalogDigest = expected.evidenceCatalogDigest

/-- This controls only whether verified pointers may accompany a retry context, not stage retry admission. -/
def requirementsRetryContextAllowed
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs) : Prop :=
  evidencePointerAllowed review expected record ∧ retryInputsMatch expected approved

structure RequirementsStageState where
  review : RequirementsReview
  binding : ReviewBinding
  operatorApproved : Bool
  deriving DecidableEq, Repr

/-- A read-only projection may attach only a verified repair binding to a retry context. -/
structure RequirementsRetryContext where
  review : RequirementsReview
  binding : ReviewBinding
  evidenceBinding : ReviewBinding
  approvedInputs : ApprovedRetryInputs
  operatorApproved : Bool
  deriving DecidableEq, Repr

/-- Context construction requires verified pointers but does not admit a retry or mutate state. -/
def makeRequirementsRetryContext
    (state : RequirementsStageState)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs)
    (_allowed : requirementsRetryContextAllowed state.review state.binding record approved) :
    RequirementsRetryContext :=
  {
    review := state.review
    binding := state.binding
    evidenceBinding := record.binding
    approvedInputs := approved
    operatorApproved := state.operatorApproved
  }

theorem sameReviewBinding_requires_full_record_equality
    (recordBinding expected : ReviewBinding)
    (bound : sameReviewBinding recordBinding expected) :
    recordBinding = expected := by
  exact bound

theorem evidence_pointer_requires_current_qualifying_block
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord)
    (allowed : evidencePointerAllowed review expected record) :
    isRequirementsMismatchBlock review := by
  exact allowed.1.1

theorem evidence_pointer_requires_same_review_binding
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord)
    (allowed : evidencePointerAllowed review expected record) :
    sameReviewBinding record.binding expected := by
  exact allowed.1.2

theorem evidence_pointer_requires_valid_private_record
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord)
    (allowed : evidencePointerAllowed review expected record) :
    validPrivateEvidenceRecord record := by
  exact allowed.2

theorem retry_requires_approved_matching_inputs
    (review : RequirementsReview)
    (expected : ReviewBinding)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs)
    (allowed : requirementsRetryContextAllowed review expected record approved) :
    retryInputsMatch expected approved := by
  exact allowed.2

theorem retry_context_preserves_review_verdict
    (state : RequirementsStageState)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs)
    (allowed : requirementsRetryContextAllowed state.review state.binding record approved) :
    (makeRequirementsRetryContext state record approved allowed).review.verdict =
      state.review.verdict := by
  rfl

theorem retry_context_does_not_create_operator_approval
    (state : RequirementsStageState)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs)
    (allowed : requirementsRetryContextAllowed state.review state.binding record approved)
    (notApproved : state.operatorApproved = false) :
    (makeRequirementsRetryContext state record approved allowed).operatorApproved = false := by
  exact notApproved

theorem retry_context_cannot_clear_reviewer_block
    (state : RequirementsStageState)
    (record : PrivateEvidenceRecord)
    (approved : ApprovedRetryInputs)
    (allowed : requirementsRetryContextAllowed state.review state.binding record approved)
    (isBlocked : state.review.verdict = .block) :
    (makeRequirementsRetryContext state record approved allowed).review.verdict = .block := by
  rw [retry_context_preserves_review_verdict]
  exact isBlocked

#print axioms acceptance_is_conjunction
#print axioms veto_is_disjunction
#print axioms stop_source_classifies_each_case
#print axioms reviewer_only_mutant_counterexample
#print axioms recovered_graph_pass_requires_fresh_reviewer
#print axioms recovered_graph_pass_requires_all_feedback_cleared
#print axioms recovered_graph_pass_requires_evidence
#print axioms recovered_graph_pass_requires_deterministic_checks
#print axioms graph_block_retains_confirmed_and_unresolved
#print axioms sameReviewBinding_requires_full_record_equality
#print axioms evidence_pointer_requires_current_qualifying_block
#print axioms evidence_pointer_requires_same_review_binding
#print axioms evidence_pointer_requires_valid_private_record
#print axioms retry_requires_approved_matching_inputs
#print axioms retry_context_preserves_review_verdict
#print axioms retry_context_does_not_create_operator_approval
#print axioms retry_context_cannot_clear_reviewer_block
