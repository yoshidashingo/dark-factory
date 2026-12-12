/--
Finite self-host grant model. Python is the boundary that validates and
normalizes repository paths; `ClassifiedPath` carries that concrete decision
into this model. The shared JSON vectors bind those decisions to the Python
policy. Unicode normalization, Git state, and filesystem behavior are outside
the proof.
-/
inductive SelfHostPathClass where
  | execution
  | verification
  | ordinary
  | hardDeny
  | unknown
  deriving DecidableEq, Repr, Inhabited

structure ClassifiedPath where
  path : String
  classification : SelfHostPathClass
  hardDenied : Bool
  deriving DecidableEq, Repr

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
  paths : List String
  deriving DecidableEq, Repr

def pathClassAt : List ClassifiedPath → String → SelfHostPathClass
  | [], _ => .unknown
  | row :: rest, path =>
      if row.path == path then row.classification else pathClassAt rest path

def pathHardDeniedAt : List ClassifiedPath → String → Bool
  | [], _ => false
  | row :: rest, path => if row.path == path then row.hardDenied else pathHardDeniedAt rest path

def pathMember : List String → String → Bool
  | [], _ => false
  | candidate :: rest, path => (candidate == path) || pathMember rest path

def classCanBeGranted (classification : SelfHostPathClass) : Bool :=
  match classification with
  | .execution | .verification | .ordinary => true
  | .hardDeny | .unknown => false

def grantContainsClass
    (classifications : List ClassifiedPath)
    (paths : List String)
    (classification : SelfHostPathClass) : Bool :=
  match paths with
  | [] => false
  | path :: rest =>
      decide (pathClassAt classifications path = classification) ||
        grantContainsClass classifications rest classification

/-- Execution code cannot share one grant with independent verification. -/
def selfHostGrantAllowed
    (classifications : List ClassifiedPath)
    (paths : List String) : Bool :=
  !paths.isEmpty &&
  paths.all (fun path =>
    classCanBeGranted (pathClassAt classifications path) &&
    !pathHardDeniedAt classifications path) &&
  !(grantContainsClass classifications paths .execution &&
    grantContainsClass classifications paths .verification)

/-- A match is exact in both the pinned scope and the selected path ID. -/
def selfHostGrantMatches
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (path : String) : Bool :=
  decide (grant.scope = current) && pathMember grant.paths path

def applySelfHostHardDeny (hardDenied grantWouldAllow : Bool) : Bool :=
  if hardDenied then false else grantWouldAllow

def selfHostAuthorize
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (classifications : List ClassifiedPath)
    (path : String)
    (hardDenied : Bool) : Bool :=
  applySelfHostHardDeny
    (hardDenied || pathHardDeniedAt classifications path ||
      decide (pathClassAt classifications path = .hardDeny))
    (selfHostGrantMatches grant current path &&
      (selfHostGrantAllowed classifications grant.paths &&
        classCanBeGranted (pathClassAt classifications path)))

theorem hard_deny_overrides_a_matching_grant :
    applySelfHostHardDeny true true = false := by
  rfl

theorem unknown_paths_are_not_grantable (path : String) :
    selfHostGrantAllowed [] [path] = false := by
  rfl

theorem an_empty_grant_is_not_allowed (classifications : List ClassifiedPath) :
    selfHostGrantAllowed classifications [] = false := by
  simp [selfHostGrantAllowed]

theorem execution_and_verification_cannot_share_a_grant :
    selfHostGrantAllowed
      [ { path := "factory.py", classification := .execution, hardDenied := false }
      , { path := "test_factory.py", classification := .verification, hardDenied := false }
      ]
      ["factory.py", "test_factory.py"] = false := by
  decide

theorem authorization_requires_exact_scope_and_path
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (classifications : List ClassifiedPath)
    (path : String)
    (hardDenied : Bool)
    (authorized : selfHostAuthorize grant current classifications path hardDenied = true) :
    selfHostGrantMatches grant current path = true := by
  have matchAllowed : selfHostGrantMatches grant current path = true := by
    unfold selfHostAuthorize at authorized
    cases denied : (hardDenied || pathHardDeniedAt classifications path ||
        decide (pathClassAt classifications path = SelfHostPathClass.hardDeny)) with
    | true => simp [applySelfHostHardDeny, denied] at authorized
    | false =>
        cases matched : selfHostGrantMatches grant current path with
        | false => simp [applySelfHostHardDeny, denied, matched] at authorized
        | true => rfl
  exact matchAllowed

theorem changed_pinned_scope_is_denied
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (classifications : List ClassifiedPath)
    (path : String)
    (scopeMismatch : grant.scope ≠ current) :
    selfHostAuthorize grant current classifications path false = false := by
  cases result : selfHostAuthorize grant current classifications path false with
  | false => rfl
  | true =>
      have exactMatch := authorization_requires_exact_scope_and_path
        grant current classifications path false result
      have mismatchForcesDenial :
          selfHostGrantMatches grant current path = false := by
        simp [selfHostGrantMatches, scopeMismatch]
      rw [mismatchForcesDenial] at exactMatch
      contradiction

theorem a_hard_denied_path_cannot_be_authorized
    (grant : SelfHostGrant)
    (current : SelfHostScope)
    (classifications : List ClassifiedPath)
    (path : String)
    (hardDenied : Bool)
    (denied : hardDenied = true) :
    selfHostAuthorize grant current classifications path hardDenied = false := by
  simp [selfHostAuthorize, applySelfHostHardDeny, denied]

#print axioms hard_deny_overrides_a_matching_grant
#print axioms unknown_paths_are_not_grantable
#print axioms execution_and_verification_cannot_share_a_grant
#print axioms authorization_requires_exact_scope_and_path
#print axioms changed_pinned_scope_is_denied
