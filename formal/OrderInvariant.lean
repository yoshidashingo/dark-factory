import OrderModel

theorem cancelled_event_is_rejected (event : OrderEvent) :
    transition .cancelled event = .rejected := by
  cases event <;> rfl

#print axioms cancelled_event_is_rejected
