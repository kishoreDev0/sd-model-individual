"""StrategySpec and the plan objects the solver produces.

A StrategySpec is the *only* thing the solver and the execution engine accept.
Constructing one requires provenance: which real source the numbers came from,
when it was observed, and which person observed/owns it. There is no code path
that produces a StrategySpec from invented numbers.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import LegalStatus, ResourceKind, SourceType, StrategyStatus


class Provenance(BaseModel):
    """Where a number came from. Required; there is no default."""

    model_config = ConfigDict(frozen=True)

    source_type: SourceType
    source_ref: str = Field(
        min_length=3,
        description="URL, API endpoint + request id, or the manual-entry record id",
    )
    observed_at: datetime
    observed_by: str = Field(description="person key of the human who verified this")

    @model_validator(mode="after")
    def _tz_aware(self) -> "Provenance":
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.observed_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("observed_at is in the future; this is not a real observation")
        return self

    def age(self, now: datetime | None = None) -> timedelta:
        return (now or datetime.now(timezone.utc)) - self.observed_at


class LegalAssessment(BaseModel):
    """First-pass legal classification. Never authoritative on its own."""

    model_config = ConfigDict(frozen=True)

    status: LegalStatus = LegalStatus.UNREVIEWED
    notes: str = ""
    citations: tuple[str, ...] = ()
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None

    @property
    def human_reviewed(self) -> bool:
        return self.reviewed_by is not None and self.reviewed_at is not None


class StrategySpec(BaseModel):
    """A single, real, attributable money-or-time opportunity."""

    model_config = ConfigDict(frozen=True)

    strategy_key: str = Field(min_length=3, max_length=128)
    title: str = Field(min_length=3, max_length=256)
    scanner: str

    resource_kind: ResourceKind
    capital_required_usd: Decimal = Field(default=Decimal("0"), ge=0)
    time_required_hrs: Decimal = Field(default=Decimal("0"), ge=0)

    expected_return_usd: Decimal
    return_stddev_usd: Decimal = Field(default=Decimal("0"), ge=0)
    horizon_days: int = Field(gt=0)
    confidence: float = Field(ge=0, le=1)

    person: str
    jurisdiction: str = Field(min_length=2, max_length=2)

    provenance: Provenance
    legal: LegalAssessment = LegalAssessment()
    status: StrategyStatus = StrategyStatus.DISCOVERED
    expires_at: datetime | None = None
    # Divisible strategies (e.g. staking) can take a fraction of the requested
    # capital; indivisible ones (a bank bonus, a fixed-price gig) cannot.
    divisible: bool = False
    raw: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def _resource_consistency(self) -> "StrategySpec":
        if self.resource_kind is ResourceKind.CAPITAL:
            if self.capital_required_usd <= 0:
                raise ValueError(
                    f"{self.strategy_key}: CAPITAL strategy needs capital_required_usd > 0"
                )
        elif self.resource_kind is ResourceKind.TIME:
            if self.time_required_hrs <= 0:
                raise ValueError(
                    f"{self.strategy_key}: TIME strategy needs time_required_hrs > 0"
                )
            if self.capital_required_usd > 0:
                raise ValueError(
                    f"{self.strategy_key}: TIME strategies must not consume capital; "
                    f"capital and labour hours are not fungible. Split it into two "
                    f"strategies if the work genuinely needs both."
                )
        if self.expires_at is not None and self.expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        return self

    # -- derived ------------------------------------------------------------
    @property
    def risk_adjusted_return_usd(self) -> Decimal:
        """Expected return discounted by confidence. Risk aversion is applied by
        the solver's objective, not baked in here."""
        return self.expected_return_usd * Decimal(str(self.confidence))

    @property
    def needs_human_legal_review(self) -> bool:
        return self.legal.status in (
            LegalStatus.CONDITIONAL,
            LegalStatus.AMBIGUOUS,
            LegalStatus.UNREVIEWED,
        )

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or datetime.now(timezone.utc)) >= self.expires_at

    def fingerprint(self) -> str:
        payload = "|".join(
            [
                self.strategy_key,
                self.person,
                str(self.capital_required_usd),
                str(self.time_required_hrs),
                str(self.expected_return_usd),
                self.provenance.source_ref,
            ]
        )
        return hashlib.sha256(payload.encode()).hexdigest()


class Allocation(BaseModel):
    """One line of the solver's plan."""

    model_config = ConfigDict(frozen=True)

    strategy_key: str
    person: str
    resource_kind: ResourceKind
    capital_usd: Decimal = Decimal("0")
    hours: Decimal = Decimal("0")
    expected_return_usd: Decimal = Decimal("0")
    fraction: float = 1.0


class AllocationPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    feasible: bool
    allocations: tuple[Allocation, ...] = ()
    objective_value: Decimal = Decimal("0")
    total_capital_usd: Decimal = Decimal("0")
    total_hours: Decimal = Decimal("0")
    hours_by_person: dict[str, Decimal] = Field(default_factory=dict)
    capital_by_person: dict[str, Decimal] = Field(default_factory=dict)
    expected_return_usd: Decimal = Decimal("0")
    reason: str = ""
    solver_status: str = ""

    def summary(self) -> dict:
        return {
            "feasible": self.feasible,
            "solver_status": self.solver_status,
            "reason": self.reason,
            "objective_value": str(self.objective_value),
            "total_capital_usd": str(self.total_capital_usd),
            "total_hours": str(self.total_hours),
            "expected_return_usd": str(self.expected_return_usd),
            "allocations": [
                {
                    "strategy_key": a.strategy_key,
                    "person": a.person,
                    "resource_kind": a.resource_kind.value,
                    "capital_usd": str(a.capital_usd),
                    "hours": str(a.hours),
                    "expected_return_usd": str(a.expected_return_usd),
                    "fraction": a.fraction,
                }
                for a in self.allocations
            ],
        }
