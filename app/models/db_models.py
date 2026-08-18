"""SQLAlchemy table definitions.

Money is stored as NUMERIC(18, 4) and handled as Decimal everywhere — never
float. Hours are NUMERIC(8, 2). Every row that represents an action carries a
``person`` column: no anonymous or unattributed actions exist in this system.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

MONEY = Numeric(18, 4)
HOURS = Numeric(8, 2)


class Base(DeclarativeBase):
    pass


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class IdentityMap(Base, TimestampMixin):
    """One row per person. PAN/bank tokens are stored encrypted at rest.

    The plaintext never touches this table: ``pan_ciphertext`` and
    ``bank_ref_ciphertext`` hold Fernet tokens produced by app.crypto, keyed by
    AGENT_SECRET_KEY which lives only in the environment.
    """

    __tablename__ = "identity_map"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    person: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(2), nullable=False)
    pan_ciphertext: Mapped[str | None] = mapped_column(Text)
    pan_last4: Mapped[str | None] = mapped_column(String(4))
    bank_ref_ciphertext: Mapped[str | None] = mapped_column(Text)
    bank_last4: Mapped[str | None] = mapped_column(String(4))
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    __table_args__ = (
        CheckConstraint("length(jurisdiction) = 2", name="ck_identity_jurisdiction_iso2"),
    )


class Deployment(Base, TimestampMixin):
    """Which environment owns this database.

    Written once, by whichever process touches the database first. A process
    running under a different ``AGENT_ENVIRONMENT`` is refused — see
    app/environment.py. This is what stops dev figures reaching a prod ledger.
    """

    __tablename__ = "deployment"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claimed_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("environment in ('dev', 'prod')", name="ck_deployment_environment"),
    )


class Strategy(Base, TimestampMixin):
    """A validated StrategySpec that the solver is allowed to consider."""

    __tablename__ = "strategies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    strategy_key: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    scanner: Mapped[str] = mapped_column(String(64), nullable=False)

    # Provenance — every number must be traceable to a real observation.
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    observed_by: Mapped[str] = mapped_column(String(32), nullable=False)

    # Resources. Capital and time are tracked separately and never summed.
    resource_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    capital_required_usd: Mapped[float] = mapped_column(MONEY, default=0, nullable=False)
    time_required_hrs: Mapped[float] = mapped_column(HOURS, default=0, nullable=False)

    expected_return_usd: Mapped[float] = mapped_column(MONEY, nullable=False)
    return_stddev_usd: Mapped[float] = mapped_column(MONEY, default=0, nullable=False)
    horizon_days: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False)

    person: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(2), nullable=False)

    legal_status: Mapped[str] = mapped_column(String(24), nullable=False)
    legal_notes: Mapped[str | None] = mapped_column(Text)
    legal_reviewed_by: Mapped[str | None] = mapped_column(String(64))
    legal_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    status: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    executions: Mapped[list["Execution"]] = relationship(back_populates="strategy")

    __table_args__ = (
        UniqueConstraint("strategy_key", "person", name="uq_strategy_key_person"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_strategy_confidence"),
        CheckConstraint("capital_required_usd >= 0", name="ck_strategy_capital_nonneg"),
        CheckConstraint("time_required_hrs >= 0", name="ck_strategy_time_nonneg"),
        Index("ix_strategies_status", "status"),
    )


class Execution(Base, TimestampMixin):
    """One attempt to act on a strategy, at a specific autonomy stage."""

    __tablename__ = "executions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    strategy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("strategies.id"), nullable=False
    )
    plan_id: Mapped[str | None] = mapped_column(String(36))
    person: Mapped[str] = mapped_column(String(32), nullable=False)

    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    capital_committed_usd: Mapped[float] = mapped_column(MONEY, default=0, nullable=False)
    time_committed_hrs: Mapped[float] = mapped_column(HOURS, default=0, nullable=False)
    realised_pnl_usd: Mapped[float | None] = mapped_column(MONEY)

    approval_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("approvals.id"))
    steps: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    rollback_log: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    strategy: Mapped[Strategy] = relationship(back_populates="executions")

    __table_args__ = (
        CheckConstraint("capital_committed_usd >= 0", name="ck_exec_capital_nonneg"),
        Index("ix_executions_status", "status"),
        Index("ix_executions_person", "person"),
    )


class Approval(Base, TimestampMixin):
    """A blocking human decision.

    Phase 4 requires the approval gate to actually block. The engine polls this
    table (or a CLI writes to it) — an approval is a persisted, auditable
    decision, never an in-memory flag or a log line.
    """

    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    subject_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(36), nullable=False)
    person: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_approvals_status", "status"),)


class CapitalLedger(Base, TimestampMixin):
    """Append-only money movements. Balance is derived, never stored."""

    __tablename__ = "capital_ledger"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    person: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_usd: Mapped[float] = mapped_column(MONEY, nullable=False)
    bucket: Mapped[str] = mapped_column(String(32), nullable=False)  # DEPLOYABLE | TAX_RESERVE
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    execution_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("executions.id"))
    external_ref: Mapped[str | None] = mapped_column(String(256))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )

    __table_args__ = (
        CheckConstraint("amount_usd >= 0", name="ck_capital_amount_nonneg"),
        Index("ix_capital_ledger_person", "person"),
    )


class TimeLedger(Base, TimestampMixin):
    """Append-only hours movements. Never convertible to capital_ledger rows."""

    __tablename__ = "time_ledger"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    person: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    hours: Mapped[float] = mapped_column(HOURS, nullable=False)
    week_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    execution_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("executions.id"))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )

    __table_args__ = (
        CheckConstraint("hours >= 0", name="ck_time_hours_nonneg"),
        Index("ix_time_ledger_person_week", "person", "week_start"),
    )


class TaxEvent(Base, TimestampMixin):
    """First-pass tax estimate. NOT tax advice; requires professional review."""

    __tablename__ = "tax_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    person: Mapped[str] = mapped_column(String(32), nullable=False)
    jurisdiction: Mapped[str] = mapped_column(String(2), nullable=False)
    execution_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("executions.id"))
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    gross_amount_usd: Mapped[float] = mapped_column(MONEY, nullable=False)
    estimated_rate_pct: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False)
    estimated_tax_usd: Mapped[float] = mapped_column(MONEY, nullable=False)
    rate_basis: Mapped[str] = mapped_column(Text, nullable=False)
    is_estimate: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    reviewed_by_professional: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )

    __table_args__ = (Index("ix_tax_events_person", "person"),)


class KillSwitchLog(Base, TimestampMixin):
    """Every evaluation and every action taken by the kill switch daemon."""

    __tablename__ = "kill_switch_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trigger: Mapped[str | None] = mapped_column(String(32))
    fired: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    condition_snapshot: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    actions: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    succeeded: Mapped[bool | None] = mapped_column(Boolean)
    detail: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )

    __table_args__ = (Index("ix_kill_switch_log_fired", "fired"),)


class LegalCorpusDoc(Base, TimestampMixin):
    """A verified piece of legal source text.

    Rows are only ever created from a real, cited public source or by a human
    pasting verified text. Nothing in this codebase generates legal content.
    """

    __tablename__ = "legal_corpus"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    jurisdiction: Mapped[str] = mapped_column(String(2), nullable=False)
    citation: Mapped[str] = mapped_column(String(256), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    supplied_by: Mapped[str] = mapped_column(String(64), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (UniqueConstraint("checksum", name="uq_legal_corpus_checksum"),)


class CycleRun(Base, TimestampMixin):
    """One orchestrator weekly cycle: scan -> gate -> solve -> execute."""

    __tablename__ = "cycle_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    week_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    strategies_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    strategies_cleared: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    plan_feasible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    executions_started: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    __table_args__ = (UniqueConstraint("week_start", name="uq_cycle_week"),)
