/- The Python boundary validates and normalizes SHA-256 text. This model
   treats that digest as its bounded 256-bit numeric value. -/
abbrev RecipeDigest := Nat

def validRecipeDigest (digest : RecipeDigest) : Bool := decide (digest < 2 ^ 256)

def previewAllowed (approvedDigest currentDigest : Option RecipeDigest) : Bool :=
  match approvedDigest, currentDigest with
  | some approved, some current =>
      decide (approved = current ∧ validRecipeDigest approved = true)
  | _, _ => false

theorem preview_requires_same_valid_digest
    (approvedDigest currentDigest : Option RecipeDigest)
    (allowed : previewAllowed approvedDigest currentDigest = true) :
    ∃ digest,
      approvedDigest = some digest ∧
      currentDigest = some digest ∧
      validRecipeDigest digest = true := by
  cases approvedDigest with
  | none => simp [previewAllowed] at allowed
  | some approved =>
    cases currentDigest with
    | none => simp [previewAllowed] at allowed
    | some current =>
      simp [previewAllowed] at allowed
      rcases allowed with ⟨same, valid⟩
      subst current
      exact ⟨approved, rfl, rfl, valid⟩

theorem missing_spec_digest_denies_preview (currentDigest : Option RecipeDigest) :
    previewAllowed none currentDigest = false := by
  cases currentDigest <;> rfl

theorem missing_current_digest_denies_preview (approvedDigest : Option RecipeDigest) :
    previewAllowed approvedDigest none = false := by
  cases approvedDigest <;> rfl

#print axioms preview_requires_same_valid_digest
#print axioms missing_spec_digest_denies_preview
#print axioms missing_current_digest_denies_preview
