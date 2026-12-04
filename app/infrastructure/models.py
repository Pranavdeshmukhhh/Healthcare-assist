"""SQLAlchemy 2.x ORM models for PostgreSQL & SQLite with multi-tenant isolation."""
from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Shared declarative base for all application ORM models and Alembic."""


class OrganizationModel(Base):
    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class UserModel(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('doctor', 'pharmacist', 'owner')", name="ck_users_role"),
        Index("ix_users_org_id", "organization_id"),
    )

    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_users_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)


class PatientProfileModel(Base):
    __tablename__ = "patient_profiles"
    __table_args__ = (
        Index("ix_patient_profiles_org", "organization_id"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_patient_profiles_org_id", ondelete="RESTRICT"),
        primary_key=True,
        default="clinic_default",
        server_default="clinic_default",
    )
    patient_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    allergies_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    current_meds_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)


class PrescriptionModel(Base):
    __tablename__ = "prescriptions"
    __table_args__ = (
        UniqueConstraint("organization_id", "prescription_id", name="uq_prescriptions_org_id"),
        Index("ix_prescriptions_patient_id", "patient_id"),
        Index("ix_prescriptions_status_created", "status", "created_at"),
        Index("ix_prescriptions_org_patient", "organization_id", "patient_id"),
        Index("ix_prescriptions_org_status_created", "organization_id", "status", "created_at"),
    )

    prescription_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_prescriptions_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    patient_id: Mapped[str] = mapped_column(String(64), nullable=False)
    medicine_name: Mapped[str] = mapped_column(String(160), nullable=False)
    dosage: Mapped[str] = mapped_column(String(255), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft", server_default="draft")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    allergies_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    current_meds_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")


class PrescriptionItemModel(Base):
    __tablename__ = "prescription_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "prescription_id"],
            ["prescriptions.organization_id", "prescriptions.prescription_id"],
            name="fk_rx_items_org_prescription",
            ondelete="CASCADE",
        ),
        Index("ix_rx_items_prescription_id", "prescription_id"),
        Index("ix_rx_items_org_rx", "organization_id", "prescription_id"),
    )

    item_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_rx_items_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    prescription_id: Mapped[str] = mapped_column(String(64), nullable=False)
    medicine_name: Mapped[str] = mapped_column(String(160), nullable=False)
    dosage: Mapped[str] = mapped_column(String(255), nullable=False)
    item_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="draft", server_default="draft"
    )


class IdempotencyKeyModel(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        Index("ix_idem_prescription_id", "prescription_id"),
        Index("ix_idem_org_rx", "organization_id", "prescription_id"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_idempotency_keys_org_id", ondelete="RESTRICT"),
        primary_key=True,
        default="clinic_default",
        server_default="clinic_default",
    )
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    prescription_id: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="in_progress", server_default="in_progress"
    )
    response_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class InventoryModel(Base):
    __tablename__ = "inventory"
    __table_args__ = (
        CheckConstraint("quantity >= 0", name="ck_inventory_non_negative"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_inventory_org_id", ondelete="RESTRICT"),
        primary_key=True,
        default="clinic_default",
        server_default="clinic_default",
    )
    medicine_name: Mapped[str] = mapped_column(String(160), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    reorder_threshold: Mapped[int] = mapped_column(Integer, nullable=False)


class InventoryMovementModel(Base):
    __tablename__ = "inventory_movements"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "medicine_name"],
            ["inventory.organization_id", "inventory.medicine_name"],
            name="fk_inv_mov_org_medicine",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "prescription_id"],
            ["prescriptions.organization_id", "prescriptions.prescription_id"],
            name="fk_inv_mov_org_prescription",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_inv_mov_org_idem"),
        Index("ix_inv_mov_medicine", "medicine_name"),
        Index("ix_inv_mov_rx", "prescription_id"),
        Index("ix_inv_mov_org_rx", "organization_id", "prescription_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_inv_mov_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    medicine_name: Mapped[str] = mapped_column(String(160), nullable=False)
    prescription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class AuditLogModel(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_timestamp", "timestamp"),
        Index("ix_audit_org_id", "organization_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_audit_log_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    timestamp: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    prev_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, default="0" * 64, server_default="0" * 64
    )
    event_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )


class DrugCacheModel(Base):
    __tablename__ = "drug_cache"

    drug_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[str] = mapped_column(String(64), nullable=False)


class SeededPatientModel(Base):
    __tablename__ = "seeded_patients"

    patient_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seeded_at: Mapped[str] = mapped_column(String(64), nullable=False)


class OutboxEventModel(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key", name="uq_outbox_org_idem"),
        Index("ix_outbox_status_retry", "status", "next_retry_at"),
        Index("ix_outbox_status_lease", "status", "lease_expires_at"),
        Index("ix_outbox_aggregate_id", "aggregate_id"),
        Index("ix_outbox_org_status_retry", "organization_id", "status", "next_retry_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_outbox_events_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_retry_at: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fence_token: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    traceparent: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    processed_at: Mapped[str | None] = mapped_column(String(64), nullable=True)


class NotificationDedupModel(Base):
    __tablename__ = "notification_dedup"
    __table_args__ = (
        UniqueConstraint("organization_id", "dedup_key", name="uq_notif_dedup_org_key"),
        Index("ix_notif_dedup_org", "organization_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("organizations.id", name="fk_notif_dedup_org_id", ondelete="RESTRICT"),
        nullable=False,
        default="clinic_default",
        server_default="clinic_default",
    )
    dedup_key: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
