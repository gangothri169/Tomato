from app.errors import AppError
from app.models import OrderStatus, PaymentStatus, Role

# Allowed transitions in the Tomato Live order lifecycle
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.PLACED.value: {OrderStatus.ACCEPTED.value, OrderStatus.CANCELLED.value},
    OrderStatus.ACCEPTED.value: {OrderStatus.READY.value, OrderStatus.CANCELLED.value},
    OrderStatus.READY.value: {OrderStatus.PICKED_UP.value, OrderStatus.CANCELLED.value},
    OrderStatus.PICKED_UP.value: {OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value},
    OrderStatus.DELIVERED.value: set(),
    OrderStatus.CANCELLED.value: set(),
}

# Which roles are allowed to trigger each target status
ROLE_TRANSITION_PERMISSIONS: dict[str, set[str]] = {
    OrderStatus.ACCEPTED.value: {Role.RESTAURANT.value, Role.ADMIN.value},
    OrderStatus.READY.value: {Role.RESTAURANT.value, Role.ADMIN.value},
    OrderStatus.PICKED_UP.value: {Role.RIDER.value, Role.ADMIN.value},
    OrderStatus.DELIVERED.value: {Role.RIDER.value, Role.ADMIN.value},
    OrderStatus.CANCELLED.value: {
        Role.CUSTOMER.value,
        Role.RESTAURANT.value,
        Role.ADMIN.value,
    },
}


def validate_transition(
    current_status: str,
    target_status: str,
    payment_status: str,
    actor_role: str,
) -> None:
    """Validate order state machine legality, role permission, and payment gating."""
    if current_status == target_status:
        raise AppError(
            "INVALID_STATE_TRANSITION",
            f"Order is already in status '{current_status}'",
            status_code=409,
            details={"current_status": current_status, "target_status": target_status},
        )

    allowed_targets = ALLOWED_TRANSITIONS.get(current_status, set())
    if target_status not in allowed_targets:
        raise AppError(
            "INVALID_STATE_TRANSITION",
            f"Illegal transition from '{current_status}' to '{target_status}'",
            status_code=409,
            details={
                "current_status": current_status,
                "target_status": target_status,
                "allowed_targets": sorted(allowed_targets),
            },
        )

    allowed_roles = ROLE_TRANSITION_PERMISSIONS.get(target_status, set())
    if actor_role not in allowed_roles:
        raise AppError(
            "FORBIDDEN",
            f"Role '{actor_role}' cannot transition order to '{target_status}'",
            status_code=403,
            details={"target_status": target_status, "required_roles": sorted(allowed_roles)},
        )

    # M6: Payment must succeed before an order can be ACCEPTED
    if target_status == OrderStatus.ACCEPTED.value and payment_status != PaymentStatus.PAID.value:
        raise AppError(
            "PAYMENT_REQUIRED",
            "Order cannot be accepted before payment has succeeded",
            status_code=409,
            details={"payment_status": payment_status},
        )

    # Customers may only cancel before pickup
    if (
        target_status == OrderStatus.CANCELLED.value
        and actor_role == Role.CUSTOMER.value
        and current_status in {OrderStatus.PICKED_UP.value, OrderStatus.DELIVERED.value}
    ):
        raise AppError(
            "CANCELLATION_NOT_ALLOWED",
            f"Customer cannot cancel an order in '{current_status}' status",
            status_code=409,
        )
