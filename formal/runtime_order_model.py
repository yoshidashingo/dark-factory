"""Small executable order transition fixture for acceptance condition F11.

This is a representative model used by the Lean pilot tests, not production code.
"""

from enum import Enum


class OrderState(Enum):
    PENDING = "pending"
    PAID = "paid"
    CANCELLED = "cancelled"
    SHIPPED = "shipped"


class OrderEvent(Enum):
    PAY = "pay"
    CANCEL = "cancel"
    SHIP = "ship"


_TRANSITIONS = {
    (OrderState.PENDING, OrderEvent.PAY): OrderState.PAID,
    (OrderState.PENDING, OrderEvent.CANCEL): OrderState.CANCELLED,
    (OrderState.PAID, OrderEvent.CANCEL): OrderState.CANCELLED,
    (OrderState.PAID, OrderEvent.SHIP): OrderState.SHIPPED,
}


def transition(state: OrderState, event: OrderEvent) -> tuple[bool, OrderState]:
    """Return (accepted, resulting state); rejected events preserve state."""
    if state is OrderState.CANCELLED:
        return False, state

    next_state = _TRANSITIONS.get((state, event))
    if next_state is None:
        return False, state
    return True, next_state
