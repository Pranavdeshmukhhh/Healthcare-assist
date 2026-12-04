"""Tests for explicit prescription state machine, optimistic locking, and circuit breaker."""
import pytest

from app.domain.prescription import (
    InvalidStateTransitionError,
    PrescriptionStatus,
    validate_transition,
)
from app.integrations.base import CircuitBreaker, CircuitOpenError


def test_valid_state_transitions():
    validate_transition(PrescriptionStatus.DRAFT, PrescriptionStatus.PENDING_APPROVAL)
    validate_transition(PrescriptionStatus.DRAFT, PrescriptionStatus.REJECTED)
    validate_transition(PrescriptionStatus.PENDING_APPROVAL, PrescriptionStatus.APPROVED)
    validate_transition(PrescriptionStatus.PENDING_APPROVAL, PrescriptionStatus.REJECTED)
    validate_transition(PrescriptionStatus.APPROVED, PrescriptionStatus.DISPENSED)
    validate_transition(PrescriptionStatus.APPROVED, PrescriptionStatus.CANCELLED)


@pytest.mark.parametrize(
    "current,target",
    [
        (PrescriptionStatus.DRAFT, PrescriptionStatus.DISPENSED),
        (PrescriptionStatus.DRAFT, PrescriptionStatus.CANCELLED),
        (PrescriptionStatus.PENDING_APPROVAL, PrescriptionStatus.DISPENSED),
        (PrescriptionStatus.REJECTED, PrescriptionStatus.APPROVED),
        (PrescriptionStatus.DISPENSED, PrescriptionStatus.CANCELLED),
        (PrescriptionStatus.CANCELLED, PrescriptionStatus.DISPENSED),
    ],
)
def test_invalid_state_transitions_raise(current, target):
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(current, target)


def test_submit_approve_cancel_flow_and_invalid_transitions_409(
    client, doctor_headers, pharmacist_headers
):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_sm_001",
        "symptoms": "fever",
        "use_memory": False,
    }, headers=doctor_headers)
    assert visit.status_code == 200
    rx = visit.json()["prescription"]
    rx_id = rx["prescription_id"]
    assert rx["status"] == "draft"
    assert rx["version"] == 1

    # Cannot dispense a DRAFT prescription -> 409
    r_disp_draft = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert r_disp_draft.status_code == 409

    # Submit DRAFT -> PENDING_APPROVAL (version 1 -> 2)
    r_sub = client.post(
        "/doctor/submit",
        json={"prescription_id": rx_id, "expected_version": 1},
        headers=doctor_headers,
    )
    assert r_sub.status_code == 200
    assert r_sub.json()["status"] == "pending_approval"
    assert r_sub.json()["version"] == 2

    # Stale version approve -> 409
    r_stale = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id, "expected_version": 1},
        headers=doctor_headers,
    )
    assert r_stale.status_code == 409

    # Valid approve PENDING_APPROVAL -> APPROVED (version 2 -> 3)
    r_app = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id, "expected_version": 2},
        headers=doctor_headers,
    )
    assert r_app.status_code == 200
    assert r_app.json()["status"] == "approved"
    assert r_app.json()["version"] == 3

    # Cancel APPROVED -> CANCELLED (version 3 -> 4)
    r_cancel = client.post(
        "/doctor/cancel",
        json={"prescription_id": rx_id, "expected_version": 3},
        headers=doctor_headers,
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"

    # Terminal CANCELLED cannot be dispensed -> 409
    r_disp_cancel = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert r_disp_cancel.status_code == 409


def test_circuit_breaker_opens_and_recovers(monkeypatch):
    cb = CircuitBreaker("test_provider", failure_threshold=2, recovery_timeout_s=10.0)
    assert cb.state == "closed"

    cb.before_call()
    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"

    with pytest.raises(CircuitOpenError):
        cb.before_call()

    # Fast-forward recovery_timeout_s via reset/monotonic check
    cb._opened_at = cb._opened_at - 15.0  # type: ignore[operator]
    assert cb.state == "half_open"
    cb.before_call()
    cb.record_success()
    assert cb.state == "closed"
