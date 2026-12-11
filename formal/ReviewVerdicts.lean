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

#print axioms acceptance_is_conjunction
#print axioms veto_is_disjunction
#print axioms stop_source_classifies_each_case
#print axioms reviewer_only_mutant_counterexample
