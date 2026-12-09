inductive OrderState where
  | pending
  | paid
  | cancelled
  | shipped
  deriving DecidableEq, Repr

inductive OrderEvent where
  | pay
  | cancel
  | ship
  deriving DecidableEq, Repr

inductive OrderDecision where
  | rejected
  | accepted (next : OrderState)
  deriving DecidableEq, Repr

def transition (state : OrderState) (event : OrderEvent) : OrderDecision :=
  match state, event with
  | .pending, .pay => .accepted .paid
  | .pending, .cancel => .accepted .cancelled
  | .pending, .ship => .rejected
  | .paid, .pay => .rejected
  | .paid, .cancel => .accepted .cancelled
  | .paid, .ship => .accepted .shipped
  | .cancelled, .pay => .rejected
  | .cancelled, .cancel => .rejected
  | .cancelled, .ship => .rejected
  | .shipped, .pay => .rejected
  | .shipped, .cancel => .rejected
  | .shipped, .ship => .rejected
