/--
Finite state model for the ordering and retry rules of the Factory stages.
It proves only properties of this model. SQLite locking, digest computation,
reviewer identity and persistence remain runtime responsibilities.
-/
inductive Stage where
  | analyze
  | graph
  | requirements
  | spec
  | implement
  | preview
  | verify
  | report
  deriving DecidableEq, Repr, Inhabited

def verifyPrerequisites : List Stage :=
  [.analyze, .graph, .requirements, .spec, .implement, .preview]

def stageMember : List Stage → Stage → Bool
  | [], _ => false
  | candidate :: rest, stage => decide (candidate = stage) || stageMember rest stage

def allStagesPassed (passed : List Stage) (required : List Stage) : Bool :=
  required.all (fun stage => stageMember passed stage)

/-- `verify` may start only when every earlier stage has a passing review. -/
def verifyGate (passedApprovals : List Stage) : Bool :=
  allStagesPassed passedApprovals verifyPrerequisites

def MAX_STAGE_ATTEMPTS : Nat := 3

/-- The initial attempt and every retry consume the same bounded budget. -/
def attemptWithinBudget (attempts : Nat) : Bool :=
  decide (attempts < MAX_STAGE_ATTEMPTS)

def natMember : List Nat → Nat → Bool
  | [], _ => false
  | candidate :: rest, digest => decide (candidate = digest) || natMember rest digest

def blockedDigest (blockedDigests : List Nat) (digest : Nat) : Bool :=
  natMember blockedDigests digest

/-- A digest previously blocked in this run cannot later be stored as passed. -/
def mayStorePass (blockedDigests : List Nat) (digest : Nat) : Bool :=
  !blockedDigest blockedDigests digest

structure EvidenceReconsideration where
  stage : Stage
  attempt : Nat
  terminalBlockPersisted : Bool
  reconsiderationsUsed : Nat
  additionalEvidenceValidated : Bool
  newIndependentSession : Bool
  deriving DecidableEq, Repr

/--
Issue #72's single supplemental review is permitted only inside the initial
analyze attempt, before a terminal BLOCK is persisted, with new evidence and
a new independent review session. It does not create another stage attempt.
-/
def mayReconsiderWithinAttempt (context : EvidenceReconsideration) : Bool :=
  decide (context.stage = .analyze) &&
  decide (context.attempt = 1) &&
  !context.terminalBlockPersisted &&
  decide (context.reconsiderationsUsed = 0) &&
  context.additionalEvidenceValidated &&
  context.newIndependentSession

def sameAttemptNumber (context : EvidenceReconsideration) : Nat :=
  context.attempt

theorem verify_requires_all_predecessor_approvals
    (approvals : List Stage)
    (verifyAllowed : verifyGate approvals = true) :
    stageMember approvals .analyze = true ∧
    stageMember approvals .graph = true ∧
    stageMember approvals .requirements = true ∧
    stageMember approvals .spec = true ∧
    stageMember approvals .implement = true ∧
    stageMember approvals .preview = true := by
  simp [verifyGate, allStagesPassed, verifyPrerequisites] at verifyAllowed
  exact verifyAllowed

theorem verify_refuses_missing_predecessor_approval :
    verifyGate [.analyze, .graph, .requirements, .spec, .implement] = false := by
  decide

theorem verify_allows_complete_predecessor_approvals :
    verifyGate [.analyze, .graph, .requirements, .spec, .implement, .preview] = true := by
  decide

theorem exhausted_attempt_budget_refuses_next_attempt :
    attemptWithinBudget MAX_STAGE_ATTEMPTS = false := by
  decide

theorem an_attempt_below_budget_is_available :
    attemptWithinBudget 2 = true := by
  decide

theorem blocked_digest_cannot_be_passed
    (blocked : List Nat)
    (digest : Nat)
    (wasBlocked : blockedDigest blocked digest = true) :
    mayStorePass blocked digest = false := by
  unfold mayStorePass
  cases status : blockedDigest blocked digest with
  | false =>
      rw [status] at wasBlocked
      contradiction
  | true => rfl

theorem an_unblocked_digest_may_be_passed :
    mayStorePass [1, 2] 3 = true := by
  decide

theorem issue_72_supplemental_review_is_allowed_in_initial_attempt :
    mayReconsiderWithinAttempt {
      stage := .analyze
      attempt := 1
      terminalBlockPersisted := false
      reconsiderationsUsed := 0
      additionalEvidenceValidated := true
      newIndependentSession := true
    } = true := by
  rfl

theorem issue_72_reconsideration_does_not_consume_a_new_attempt :
    sameAttemptNumber {
      stage := .analyze
      attempt := 1
      terminalBlockPersisted := false
      reconsiderationsUsed := 0
      additionalEvidenceValidated := true
      newIndependentSession := true
    } = 1 := by
  rfl

theorem issue_72_cannot_reopen_a_persisted_block :
    mayReconsiderWithinAttempt {
      stage := .analyze
      attempt := 1
      terminalBlockPersisted := true
      reconsiderationsUsed := 0
      additionalEvidenceValidated := true
      newIndependentSession := true
    } = false := by
  rfl

theorem issue_72_cannot_repeat_the_supplemental_review :
    mayReconsiderWithinAttempt {
      stage := .analyze
      attempt := 1
      terminalBlockPersisted := false
      reconsiderationsUsed := 1
      additionalEvidenceValidated := true
      newIndependentSession := true
    } = false := by
  rfl

#print axioms verify_requires_all_predecessor_approvals
#print axioms verify_refuses_missing_predecessor_approval
#print axioms exhausted_attempt_budget_refuses_next_attempt
#print axioms blocked_digest_cannot_be_passed
#print axioms issue_72_supplemental_review_is_allowed_in_initial_attempt
