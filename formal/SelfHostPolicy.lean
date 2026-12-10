/--
Finite policy model for self-host grants. Naturals stand for canonicalized
identity values, digests, image identifiers, and exact repository paths.
Parsing, filesystem checks, and race resistance are outside this model.
-/
structure SelfHostScope where
  repoRoot : Nat
  gitCommonDir : Nat
  baseRevision : Nat
  issueIdentity : Nat
  issueSha256 : Nat
  runnerSha256 : Nat
  recipeSha256 : Nat
  imageId : Nat
  deriving DecidableEq, Repr

structure SelfHostGrant where
  scope : SelfHostScope
  paths : List Nat
  deriving DecidableEq, Repr

/-- The finite exact-scope and exact-path grant predicate. -/
def selfHostGrantMatches
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (path : Nat) : Bool :=
  decide (grant.scope = current) && decide (path ∈ grant.paths)

/-- Apply hard-deny policy before the grant allow decision. -/
def applySelfHostHardDeny (hardDenied grantWouldAllow : Bool) : Bool :=
  if hardDenied then false else grantWouldAllow

def selfHostAuthorize
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (path : Nat)
    (hardDenied : Bool) : Bool :=
  applySelfHostHardDeny hardDenied (selfHostGrantMatches grant current path)

theorem hard_deny_overrides_a_matching_grant :
    applySelfHostHardDeny true true = false := by
  rfl

theorem authorization_requires_exact_scope_and_path
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (path : Nat)
    (authorized : selfHostAuthorize grant current path false = true) :
    grant.scope = current ∧ path ∈ grant.paths := by
  simp [selfHostAuthorize, applySelfHostHardDeny, selfHostGrantMatches] at authorized
  exact authorized

theorem changed_pinned_scope_is_denied
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (path : Nat)
    (scopeMismatch : grant.scope ≠ current) :
    selfHostAuthorize grant current path false = false := by
  cases result : selfHostAuthorize grant current path false with
  | false => rfl
  | true =>
      have exactScope := authorization_requires_exact_scope_and_path grant current path result
      exact False.elim (scopeMismatch exactScope.1)

#print axioms hard_deny_overrides_a_matching_grant
#print axioms authorization_requires_exact_scope_and_path
#print axioms changed_pinned_scope_is_denied
