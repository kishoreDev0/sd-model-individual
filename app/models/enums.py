"""Shared vocabulary. Used by both the SQLAlchemy tables and the pydantic specs."""

from __future__ import annotations

from enum import Enum


class LegalStatus(str, Enum):
    """Outcome of the legal gate for a strategy in a given jurisdiction."""

    CLEAR = "CLEAR"
    CONDITIONAL = "CONDITIONAL"
    AMBIGUOUS = "AMBIGUOUS"
    PROHIBITED = "PROHIBITED"
    # Assigned when the legal corpus has no verified text covering the
    # strategy at all. Treated exactly as strictly as AMBIGUOUS.
    UNREVIEWED = "UNREVIEWED"


class ResourceKind(str, Enum):
    """Capital and time are separate, non-fungible resources."""

    CAPITAL = "CAPITAL"
    TIME = "TIME"


class SourceType(str, Enum):
    """Where a scanner's numbers came from. There is no SIMULATED member."""

    MANUAL_ENTRY = "MANUAL_ENTRY"  # human pasted a verified, observed offer
    LIVE_API = "LIVE_API"  # real API response, provider recorded
    PUBLIC_FEED = "PUBLIC_FEED"  # documented public data file / RSS / CSV


class StrategyStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    LEGAL_REVIEW_REQUIRED = "LEGAL_REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class ExecutionStage(str, Enum):
    """Staged autonomy. Ordering matters — see app/execution/staging.py."""

    DRY_RUN = "DRY_RUN"
    STAGED = "STAGED"  # smallest real amount, human approval
    BOUNDED = "BOUNDED"  # autonomous within hard caps
    FULL = "FULL"  # only after a validated track record


class ExecutionStatus(str, Enum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    ROLLED_BACK = "ROLLED_BACK"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class LedgerDirection(str, Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


class KillSwitchTrigger(str, Enum):
    HARD_DEADLINE = "HARD_DEADLINE"
    CAPITAL_FLOOR_BREACH = "CAPITAL_FLOOR_BREACH"
    NO_VIABLE_STRATEGY = "NO_VIABLE_STRATEGY"
    MANUAL = "MANUAL"
