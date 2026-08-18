"""Staged autonomy, enforced in code.

The ceilings below are module constants, not config values. Config can only make
them *tighter*: :meth:`StageGuard.first_deployment_cap` returns the minimum of the
configured figure and the hard ceiling, so editing agent.yaml cannot raise the
first live deployment above $3.

Stage progression is earned, never assumed:

    DRY_RUN  -> always available
    STAGED   -> requires a clean dry run; capped at $3, one strategy, approved
    BOUNDED  -> requires MIN_STAGED_SUCCESSES real, settled, profitable STAGED runs
    FULL     -> requires MIN_BOUNDED_SUCCESSES bounded runs AND an explicit
                operator unlock recorded in the environment

There is no code path that advances a stage automatically on confidence score.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models.db_models import Execution
from app.models.enums import ExecutionStage, ExecutionStatus

# --- hard ceilings: code, not config ---------------------------------------
ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD = Decimal("3")
ABSOLUTE_POSITION_CEILING_USD = Decimal("100")
ABSOLUTE_DAILY_LOSS_CEILING_USD = Decimal("10")
STAGED_MAX_STRATEGIES = 1

MIN_STAGED_SUCCESSES = 3
MIN_BOUNDED_SUCCESSES = 10
FULL_AUTONOMY_UNLOCK_ENV = "AGENT_ALLOW_FULL_AUTONOMY"

STAGE_ORDER = (
    ExecutionStage.DRY_RUN,
    ExecutionStage.STAGED,
    ExecutionStage.BOUNDED,
    ExecutionStage.FULL,
)


class StagingViolation(RuntimeError):
    """A requested execution breaks a staging rule. Never caught and downgraded."""


@dataclass
class TrackRecord:
    dry_runs: int
    staged_successes: int
    bounded_successes: int
    failures: int

    def as_dict(self) -> dict:
        return {
            "dry_runs": self.dry_runs,
            "staged_successes": self.staged_successes,
            "bounded_successes": self.bounded_successes,
            "failures": self.failures,
        }


class StageGuard:
    def __init__(
        self, config: AppConfig, session: Session, *, force_approval: bool | None = None
    ):
        self.config = config
        self.session = session
        # The orchestrator sets this True whenever the approval flag has not been
        # legitimately unlocked. None means "decide from config and track record".
        self.force_approval = force_approval

    # -- caps ---------------------------------------------------------------
    def first_deployment_cap(self) -> Decimal:
        configured = self.config.execution.staging.max_first_deployment_usd
        return min(configured, ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD)

    def position_cap(self) -> Decimal:
        return min(
            self.config.execution.production.max_position_usd, ABSOLUTE_POSITION_CEILING_USD
        )

    def daily_loss_cap(self) -> Decimal:
        return min(
            self.config.execution.production.daily_loss_cap_usd, ABSOLUTE_DAILY_LOSS_CEILING_USD
        )

    # -- track record -------------------------------------------------------
    def track_record(self) -> TrackRecord:
        def count(stage: ExecutionStage | None, status: ExecutionStatus, dry: bool) -> int:
            stmt = select(func.count(Execution.id)).where(
                Execution.status == status.value, Execution.dry_run.is_(dry)
            )
            if stage is not None:
                stmt = stmt.where(Execution.stage == stage.value)
            return int(self.session.execute(stmt).scalar() or 0)

        failures = int(
            self.session.execute(
                select(func.count(Execution.id)).where(
                    Execution.status.in_(
                        [ExecutionStatus.FAILED.value, ExecutionStatus.ROLLED_BACK.value]
                    ),
                    Execution.dry_run.is_(False),
                )
            ).scalar()
            or 0
        )
        return TrackRecord(
            dry_runs=count(ExecutionStage.DRY_RUN, ExecutionStatus.SUCCEEDED, True),
            staged_successes=count(ExecutionStage.STAGED, ExecutionStatus.SUCCEEDED, False),
            bounded_successes=count(ExecutionStage.BOUNDED, ExecutionStatus.SUCCEEDED, False),
            failures=failures,
        )

    def highest_permitted_stage(self) -> ExecutionStage:
        record = self.track_record()
        if record.dry_runs < 1:
            return ExecutionStage.DRY_RUN
        if record.staged_successes < MIN_STAGED_SUCCESSES:
            return ExecutionStage.STAGED
        if record.bounded_successes < MIN_BOUNDED_SUCCESSES:
            return ExecutionStage.BOUNDED
        if os.environ.get(FULL_AUTONOMY_UNLOCK_ENV) != "1":
            return ExecutionStage.BOUNDED
        return ExecutionStage.FULL

    # -- checks -------------------------------------------------------------
    def assert_stage_allowed(self, stage: ExecutionStage) -> None:
        permitted = self.highest_permitted_stage()
        if STAGE_ORDER.index(stage) > STAGE_ORDER.index(permitted):
            record = self.track_record()
            raise StagingViolation(
                f"stage {stage.value} is not unlocked. Highest permitted is "
                f"{permitted.value} given the track record {record.as_dict()}. Stages are "
                f"earned by real settled executions, never skipped."
            )

    def assert_capital_allowed(
        self, stage: ExecutionStage, *, total_capital_usd: Decimal, strategy_count: int
    ) -> None:
        if stage is ExecutionStage.DRY_RUN:
            return
        if stage is ExecutionStage.STAGED:
            cap = self.first_deployment_cap()
            if total_capital_usd > cap:
                raise StagingViolation(
                    f"first live deployment is {total_capital_usd} USD but the hard cap is "
                    f"{cap} USD (code ceiling {ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD})"
                )
            if strategy_count > STAGED_MAX_STRATEGIES:
                raise StagingViolation(
                    f"the first live stage runs exactly one strategy; got {strategy_count}"
                )
        cap = self.position_cap()
        if total_capital_usd > cap:
            raise StagingViolation(
                f"total capital {total_capital_usd} USD exceeds position cap {cap} USD"
            )

    def requires_approval(self, stage: ExecutionStage, weeks_completed: int) -> bool:
        """True when a human approval is mandatory for this execution."""
        if stage is ExecutionStage.DRY_RUN:
            return False
        if self.force_approval:
            return True
        if self.config.execution.staging.require_human_approval:
            return True
        if self.config.orchestrator.approve_every_execution:
            return True
        if weeks_completed < self.config.orchestrator.mandatory_approval_weeks:
            return True
        return stage in (ExecutionStage.STAGED,)
