"""
Explicit Prescription State Machine & Domain Exceptions.

Valid transitions:
  DRAFT            -> PENDING_APPROVAL | REJECTED
  PENDING_APPROVAL -> APPROVED | REJECTED
  APPROVED         -> DISPENSED | CANCELLED
  REJECTED         -> (terminal)
  DISPENSED        -> (terminal)
  CANCELLED        -> (terminal)
"""
from __future__ import annotations

from enum import StrEnum


class PrescriptionStatus(StrEnum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    DISPENSED = "dispensed"
    CANCELLED = "cancelled"


VALID_TRANSITIONS: dict[PrescriptionStatus, frozenset[PrescriptionStatus]] = {
    PrescriptionStatus.DRAFT: frozenset({
        PrescriptionStatus.PENDING_APPROVAL,
        PrescriptionStatus.REJECTED,
    }),
    PrescriptionStatus.PENDING_APPROVAL: frozenset({
        PrescriptionStatus.APPROVED,
        PrescriptionStatus.REJECTED,
    }),
    PrescriptionStatus.APPROVED: frozenset({
        PrescriptionStatus.DISPENSED,
        PrescriptionStatus.CANCELLED,
    }),
    PrescriptionStatus.REJECTED: frozenset(),
    PrescriptionStatus.DISPENSED: frozenset(),
    PrescriptionStatus.CANCELLED: frozenset(),
}


class DomainError(Exception):
    """Base class for clinical domain invariant violations."""


class InvalidStateTransitionError(DomainError):
    """Raised when a prescription transition is illegal in the state machine."""

    def __init__(self, current: str, target: str) -> None:
        self.current = current
        self.target = target
        super().__init__(
            f"Invalid prescription transition: '{current}' -> '{target}'"
        )


class OptimisticLockError(DomainError):
    """Raised when concurrent modification causes a version/status mismatch."""

    def __init__(self, prescription_id: str, expected_status: str, expected_version: int) -> None:
        self.prescription_id = prescription_id
        self.expected_status = expected_status
        self.expected_version = expected_version
        super().__init__(
            f"Concurrent modification on '{prescription_id}' "
            f"(expected status='{expected_status}', version={expected_version})"
        )


class InsufficientStockError(DomainError):
    """Raised when requested medicine is unavailable or stock is zero."""

    def __init__(self, medicine_name: str) -> None:
        self.medicine_name = medicine_name
        super().__init__(
            f"Cannot dispense: '{medicine_name}' is out of stock. "
            "Pharmacist/doctor review required — automatic substitution is disabled."
        )


def validate_transition(
    current: PrescriptionStatus | str,
    target: PrescriptionStatus | str,
) -> None:
    """Validate that `current -> target` is permitted; raise InvalidStateTransitionError otherwise."""
    try:
        cur_status = PrescriptionStatus(current)
        tgt_status = PrescriptionStatus(target)
    except ValueError as exc:
        raise InvalidStateTransitionError(str(current), str(target)) from exc

    allowed = VALID_TRANSITIONS.get(cur_status, frozenset())
    if tgt_status not in allowed:
        raise InvalidStateTransitionError(cur_status.value, tgt_status.value)
