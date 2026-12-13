namespace Factory.BusinessRules

def maxMinorUnits : Int := 2_147_483_647

abbrev validBounds (limit maximum : Int) : Prop :=
  0 ≤ limit ∧ limit ≤ maximum ∧ maximum ≤ maxMinorUnits

def acceptsAmount (amount limit maximum : Int) : Bool :=
  decide (validBounds limit maximum ∧ 0 ≤ amount ∧ amount ≤ maximum ∧ amount ≤ limit)

def ledgerTotal (ledger : List Int) : Int :=
  ledger.foldl (fun total amount => total + amount) 0

structure EventResult where
  accepted : Bool
  ledger : List Int
  totalMinor : Int
  deriving DecidableEq, Repr

def applyEvent (ledger : List Int) (amount limit maximum : Int) : EventResult :=
  let accepted := acceptsAmount amount limit maximum
  let nextLedger := if accepted then ledger ++ [amount] else ledger
  { accepted := accepted
    ledger := nextLedger
    totalMinor := ledgerTotal nextLedger }

theorem equality_at_limit_is_accepted :
    let result := applyEvent [] 10 10 20
    result.accepted = true ∧ result.ledger = [10] ∧ result.totalMinor = 10 := by
  decide

theorem cap_exceeded_is_rejected_and_unchanged :
    let result := applyEvent [] 11 10 20
    result.accepted = false ∧ result.ledger = [] ∧ result.totalMinor = 0 := by
  decide

theorem negative_amount_is_rejected_and_unchanged :
    let result := applyEvent [] (-1) 10 20
    result.accepted = false ∧ result.ledger = [] ∧ result.totalMinor = 0 := by
  decide

theorem amount_above_domain_is_rejected_and_unchanged :
    let result := applyEvent [] 21 10 20
    result.accepted = false ∧ result.ledger = [] ∧ result.totalMinor = 0 := by
  decide

theorem maximum_above_signed_32bit_is_rejected_and_unchanged :
    let result := applyEvent [] 0 0 2_147_483_648
    result.accepted = false ∧ result.ledger = [] ∧ result.totalMinor = 0 := by
  decide

theorem acceptance_iff_nonnegative_and_at_most_limit
    (amount limit maximum : Int)
    (bounds : validBounds limit maximum) :
    acceptsAmount amount limit maximum = true ↔ 0 ≤ amount ∧ amount ≤ limit := by
  constructor
  · intro accepted
    have h := of_decide_eq_true accepted
    rcases h with ⟨_bounds, amountNonnegative, _amountWithinMaximum, amountWithinLimit⟩
    exact ⟨amountNonnegative, amountWithinLimit⟩
  · rintro ⟨amountNonnegative, amountWithinLimit⟩
    apply decide_eq_true_eq.mpr
    rcases bounds with ⟨limitNonnegative, limitWithinMaximum, maximumWithinInt32⟩
    have amountWithinMaximum : amount ≤ maximum :=
      Int.le_trans amountWithinLimit limitWithinMaximum
    exact
      ⟨⟨limitNonnegative, limitWithinMaximum, maximumWithinInt32⟩,
        amountNonnegative, amountWithinMaximum, amountWithinLimit⟩

theorem rejection_preserves_ledger_and_total
    (ledger : List Int) (amount limit maximum : Int)
    (rejected : acceptsAmount amount limit maximum = false) :
    let result := applyEvent ledger amount limit maximum
    result.accepted = false ∧ result.ledger = ledger ∧
      result.totalMinor = ledgerTotal ledger := by
  simp [applyEvent, rejected]

theorem accepted_amount_within_approved_bounds
    (amount limit maximum : Int)
    (accepted : acceptsAmount amount limit maximum = true) :
    0 ≤ amount ∧ amount ≤ limit ∧ limit ≤ maximum ∧ maximum ≤ maxMinorUnits := by
  unfold acceptsAmount at accepted
  have h := of_decide_eq_true accepted
  rcases h with
    ⟨bounds, amountNonnegative, _amountWithinMaximum, amountWithinLimit⟩
  exact ⟨amountNonnegative, amountWithinLimit, bounds.2.1, bounds.2.2⟩

#print axioms accepted_amount_within_approved_bounds
#print axioms equality_at_limit_is_accepted
#print axioms cap_exceeded_is_rejected_and_unchanged
#print axioms negative_amount_is_rejected_and_unchanged
#print axioms amount_above_domain_is_rejected_and_unchanged
#print axioms maximum_above_signed_32bit_is_rejected_and_unchanged
#print axioms acceptance_iff_nonnegative_and_at_most_limit
#print axioms rejection_preserves_ledger_and_total

end Factory.BusinessRules
