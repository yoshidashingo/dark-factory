namespace Factory.ChangeRisk

inductive RiskBand where
  | low
  | medium
  | high
  | unknown
  deriving DecidableEq, Repr

structure GateInput where
  priorGatesPass : Bool
  clarificationPending : Bool
  clarificationAnswered : Bool
  coverageResolved : Bool
  band : RiskBand
  regressionMappingComplete : Bool
  mappedRegressionPassed : Bool
  firstRiskReviewPassed : Bool
  secondRiskReviewPassed : Bool
  riskReviewersIndependent : Bool
  humanApproved : Bool
  rollbackPlanPresent : Bool
  deriving DecidableEq, Repr

def passingInput (band : RiskBand) : GateInput :=
  { priorGatesPass := true
    clarificationPending := false
    clarificationAnswered := false
    coverageResolved := true
    band := band
    regressionMappingComplete := true
    mappedRegressionPassed := true
    firstRiskReviewPassed := true
    secondRiskReviewPassed := true
    riskReviewersIndependent := true
    humanApproved := true
    rollbackPlanPresent := true }

def canCreateSpec (input : GateInput) : Bool :=
  input.priorGatesPass && !input.clarificationPending

def regressionEvidenceGate (input : GateInput) : Bool :=
  match input.band with
  | .low => true
  | .medium | .high | .unknown =>
      input.regressionMappingComplete && input.mappedRegressionPassed

def mandatoryRiskApprovalReady (input : GateInput) : Bool :=
  match input.band with
  | .high | .unknown =>
      input.firstRiskReviewPassed &&
      input.secondRiskReviewPassed &&
      input.riskReviewersIndependent &&
      input.humanApproved &&
      input.rollbackPlanPresent
  | .low | .medium => true

def canProceedToServe (input : GateInput) : Bool :=
  input.priorGatesPass &&
  !input.clarificationPending &&
  input.coverageResolved &&
  regressionEvidenceGate input &&
  mandatoryRiskApprovalReady input

def pendingClarification : GateInput :=
  { (passingInput .low) with clarificationPending := true }

def pendingClarificationBeforeServe : GateInput :=
  { (passingInput .high) with clarificationPending := true }

def answerOnlyHighRisk : GateInput :=
  { (passingInput .high) with
    clarificationAnswered := true
    humanApproved := false }

def mediumRegressionDidNotPass : GateInput :=
  { (passingInput .medium) with mappedRegressionPassed := false }

def mediumRegressionUnmapped : GateInput :=
  { (passingInput .medium) with regressionMappingComplete := false }

def highHasOnlyOnePassingRiskReview : GateInput :=
  { (passingInput .high) with secondRiskReviewPassed := false }

def highHasOnlyTheSecondReviewPassing : GateInput :=
  { (passingInput .high) with firstRiskReviewPassed := false }

def highReviewsAreNotIndependent : GateInput :=
  { (passingInput .high) with riskReviewersIndependent := false }

def unknownHasOnlyOnePassingRiskReview : GateInput :=
  { (passingInput .unknown) with secondRiskReviewPassed := false }

def highWithoutHumanApproval : GateInput :=
  { (passingInput .high) with humanApproved := false }

def highWithoutRollbackPlan : GateInput :=
  { (passingInput .high) with rollbackPlanPresent := false }

def unknownWithUnresolvedCoverage : GateInput :=
  { (passingInput .unknown) with coverageResolved := false }

def priorGatesFailed : GateInput :=
  { (passingInput .low) with priorGatesPass := false }

theorem pending_clarification_blocks_spec :
    canCreateSpec pendingClarification = false := by
  decide

theorem pending_clarification_blocks_progress :
    canProceedToServe pendingClarificationBeforeServe = false := by
  decide

theorem prior_gates_remain_required_for_spec :
    canCreateSpec priorGatesFailed = false := by
  decide

theorem answer_alone_does_not_approve_high_risk :
    answerOnlyHighRisk.clarificationAnswered = true ∧
      mandatoryRiskApprovalReady answerOnlyHighRisk = false := by
  decide

theorem medium_requires_mapped_regression_pass :
    canProceedToServe mediumRegressionDidNotPass = false := by
  decide

theorem medium_requires_a_complete_regression_mapping :
    canProceedToServe mediumRegressionUnmapped = false := by
  decide

theorem high_requires_two_independent_passes :
    mandatoryRiskApprovalReady highHasOnlyOnePassingRiskReview = false := by
  decide

theorem high_requires_both_risk_reviews_to_pass :
    mandatoryRiskApprovalReady highHasOnlyTheSecondReviewPassing = false := by
  decide

theorem high_requires_distinct_risk_reviewers :
    mandatoryRiskApprovalReady highReviewsAreNotIndependent = false := by
  decide

theorem unknown_requires_two_independent_passes :
    mandatoryRiskApprovalReady unknownHasOnlyOnePassingRiskReview = false := by
  decide

theorem high_requires_human_approval :
    mandatoryRiskApprovalReady highWithoutHumanApproval = false := by
  decide

theorem high_requires_a_rollback_plan :
    mandatoryRiskApprovalReady highWithoutRollbackPlan = false := by
  decide

theorem unresolved_coverage_blocks_even_approved_unknown_risk :
    mandatoryRiskApprovalReady (passingInput .unknown) = true ∧
      canProceedToServe unknownWithUnresolvedCoverage = false := by
  decide

theorem unresolved_coverage_always_blocks_progress
    (input : GateInput)
    (coverageUnresolved : input.coverageResolved = false) :
    canProceedToServe input = false := by
  simp [canProceedToServe, coverageUnresolved]

theorem prior_gates_remain_required_for_progress
    (input : GateInput)
    (priorGatesFailed : input.priorGatesPass = false) :
    canProceedToServe input = false := by
  simp [canProceedToServe, priorGatesFailed]

#print axioms pending_clarification_blocks_spec
#print axioms pending_clarification_blocks_progress
#print axioms prior_gates_remain_required_for_spec
#print axioms answer_alone_does_not_approve_high_risk
#print axioms medium_requires_mapped_regression_pass
#print axioms medium_requires_a_complete_regression_mapping
#print axioms high_requires_two_independent_passes
#print axioms high_requires_both_risk_reviews_to_pass
#print axioms high_requires_distinct_risk_reviewers
#print axioms unknown_requires_two_independent_passes
#print axioms high_requires_human_approval
#print axioms high_requires_a_rollback_plan
#print axioms unresolved_coverage_blocks_even_approved_unknown_risk
#print axioms unresolved_coverage_always_blocks_progress
#print axioms prior_gates_remain_required_for_progress

end Factory.ChangeRisk
