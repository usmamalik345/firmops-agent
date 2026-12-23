"""Portable schema. Postgres extras (pgvector, tsvector, grants) live in sql/postgres.sql."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLES = ("partner", "senior", "staff", "client")
ASSIGNMENT_ROLES = ("owner", "reviewer", "cover")
SERVICE_TYPES = (
    "annual_tax_return",
    "quarterly_vat",
    "monthly_bookkeeping",
    "payroll",
    "notice_audit_response",
)
DEADLINE_STATUSES = (
    "not_started",
    "waiting_on_client",
    "ready_for_prep",
    "in_review",
    "partner_signoff",
    "filed",
    "overdue",
    "extended",
)
REQUEST_STATUSES = ("requested", "reminded", "received", "rejected_unreadable", "waived")
QUARANTINE_REASONS = (
    "low_confidence",
    "schema_error",
    "unknown_currency",
    "possible_duplicate",
    "injection_flag",
)


class Base(DeclarativeBase):
    pass


class Firm(Base):
    __tablename__ = "firms"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    country: Mapped[str] = mapped_column(String(8), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    data_salt: Mapped[str] = mapped_column(String(64), nullable=False)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id"), nullable=False, index=True)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    tax_id_enc: Mapped[str] = mapped_column(Text, nullable=False)
    tax_id_last4: Mapped[str] = mapped_column(String(4), nullable=False)
    contact_email: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    preferred_channel: Mapped[str] = mapped_column(String(16), nullable=False, default="email")

    __table_args__ = (
        CheckConstraint(
            "entity_type IN ('sole_trader','ltd','partnership','individual')",
            name="ck_client_entity",
        ),
    )


class StaffUser(Base):
    __tablename__ = "staff_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    calendar_account_ref: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    portal_client_id: Mapped[str | None] = mapped_column(ForeignKey("clients.id"))

    __table_args__ = (
        CheckConstraint(
            "role IN ('partner','senior','staff','client')",
            name="ck_staff_role",
        ),
    )


class ClientAssignment(Base):
    __tablename__ = "client_assignments"

    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), primary_key=True)
    staff_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), primary_key=True)
    assignment_role: Mapped[str] = mapped_column(String(16), primary_key=True)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[date | None] = mapped_column(Date)

    __table_args__ = (
        CheckConstraint(
            "assignment_role IN ('owner','reviewer','cover')",
            name="ck_assignment_role",
        ),
    )


class Service(Base):
    __tablename__ = "services"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    service_type: Mapped[str] = mapped_column(String(40), nullable=False)
    cadence: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_staff_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "service_type IN ('annual_tax_return','quarterly_vat','monthly_bookkeeping',"
            "'payroll','notice_audit_response')",
            name="ck_service_type",
        ),
    )


class Deadline(Base):
    __tablename__ = "deadlines"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("services.id"), nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    period_label: Mapped[str] = mapped_column(String(80), nullable=False)
    statutory_due: Mapped[date] = mapped_column(Date, nullable=False)
    internal_due: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    preparer_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False, index=True)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey("staff_users.id"))

    __table_args__ = (
        CheckConstraint(
            "status IN ('not_started','waiting_on_client','ready_for_prep','in_review',"
            "'partner_signoff','filed','overdue','extended')",
            name="ck_deadline_status",
        ),
    )


class DocumentRequest(Base):
    __tablename__ = "document_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    deadline_id: Mapped[str] = mapped_column(ForeignKey("deadlines.id"), nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    doc_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint(
            "status IN ('requested','reminded','received','rejected_unreadable','waived')",
            name="ck_request_status",
        ),
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    document_request_id: Mapped[str | None] = mapped_column(ForeignKey("document_requests.id"))
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(80), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(80), nullable=False)
    uploaded_by: Mapped[str] = mapped_column(String(32), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ingest_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")

    __table_args__ = (
        UniqueConstraint("client_id", "sha256", name="uq_document_client_sha"),
        CheckConstraint(
            "ingest_status IN ('pending','parsed','quarantined','indexed','failed')",
            name="ck_ingest_status",
        ),
    )


class DocumentChunk(Base):
    __tablename__ = "document_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), nullable=False, index=True)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_id: Mapped[str] = mapped_column(String(36), nullable=False)
    page_no: Mapped[int | None] = mapped_column(Integer)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_json: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_chunk_doc_index"),
        Index("ix_chunks_firm_client", "firm_id", "client_id"),
    )


class FinancialTransaction(Base):
    __tablename__ = "financial_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    source_document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), nullable=False)
    source_row: Mapped[int] = mapped_column(Integer, nullable=False)
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    counterparty: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    category: Mapped[str | None] = mapped_column(String(64))
    invoice_no: Mapped[str | None] = mapped_column(String(64))
    row_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    extraction_confidence: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "client_id", "source_document_id", "source_row", name="uq_txn_source_row"
        ),
        UniqueConstraint("client_id", "row_hash", name="uq_txn_row_hash"),
        CheckConstraint("direction IN ('in','out')", name="ck_txn_direction"),
    )


class IngestQuarantine(Base):
    __tablename__ = "ingest_quarantine"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), nullable=False)
    client_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    source_row: Mapped[int | None] = mapped_column(Integer)
    raw_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    resolved_by: Mapped[str | None] = mapped_column(ForeignKey("staff_users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "reason IN ('low_confidence','schema_error','unknown_currency',"
            "'possible_duplicate','injection_flag')",
            name="ck_quarantine_reason",
        ),
    )


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), nullable=False)
    parser: Mapped[str] = mapped_column(String(32), nullable=False)
    rows_loaded: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_quarantined: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunks_indexed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(36), index=True)
    intent: Mapped[str | None] = mapped_column(String(32))
    allowed_client_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    question_redacted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    answer_redacted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    route: Mapped[str | None] = mapped_column(String(16))
    trace_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ApprovalQueue(Base):
    __tablename__ = "approval_queue"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"))
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    assigned_staff_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    draft_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("staff_users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(64), unique=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','approved','edited','rejected','sent')",
            name="ck_approval_status",
        ),
        CheckConstraint(
            "action_type IN ('client_email','reminder','deadline_change')",
            name="ck_approval_action",
        ),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    agent_run_id: Mapped[str | None] = mapped_column(String(36))
    actor_type: Mapped[str | None] = mapped_column(String(16))
    actor_id: Mapped[str | None] = mapped_column(String(36))
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    client_ids_touched: Mapped[list | None] = mapped_column(JSON)
    chunk_ids: Mapped[list | None] = mapped_column(JSON)
    tool_name: Mapped[str | None] = mapped_column(String(64))
    tool_args_redacted: Mapped[dict | None] = mapped_column(JSON)
    model: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str | None] = mapped_column(String(32))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Numeric(10, 6))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    approval_id: Mapped[str | None] = mapped_column(String(36))
    outcome: Mapped[str | None] = mapped_column(String(32))


class AppSecret(Base):
    """Random signing keys created at runtime. Never a source literal."""

    __tablename__ = "app_secrets"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), nullable=False)


class ConsultationSlot(Base):
    __tablename__ = "consultation_slots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id"), nullable=False)
    staff_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False, index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")

    __table_args__ = (
        CheckConstraint("status IN ('open','booked')", name="ck_slot_status"),
    )


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firms.id"), nullable=False)
    slot_id: Mapped[str] = mapped_column(ForeignKey("consultation_slots.id"), nullable=False)
    client_id: Mapped[str] = mapped_column(ForeignKey("clients.id"), nullable=False, index=True)
    staff_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("staff_users.id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    brief_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("slot_id", name="uq_booking_slot"),
        UniqueConstraint("idempotency_key", name="uq_booking_idem"),
    )


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    idempotency_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    signature: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    valid_signature: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
