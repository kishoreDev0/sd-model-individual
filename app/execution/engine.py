"""Phase 4 — the execution engine.

Defaults and hard rules:

* **Dry run is the default.** ``execute_plan(..., live=True)`` is the only way to
  touch anything real, and even then every other guard below still applies.
* **The legal gate is re-run immediately before execution**, not trusted from
  scan time. A strategy that has drifted to AMBIGUOUS since it was planned is
  blocked even if it was approved earlier.
* **Caps are code.** ``StageGuard`` enforces the $3 first-deployment ceiling from
  a module constant; the config can only tighten it.
* **The approval gate blocks.** It waits on a database row a human has to write.
* **Failure rolls back**, in reverse order, and steps that genuinely cannot be
  reversed say so loudly instead of pretending.
* **A fired kill switch refuses everything.**
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from app.config import AppConfig
from app.execution.adapters import (
    AdapterRegistry,
    HumanActionRequired,
    Step,
    StepOutcome,
)
from app.execution.approval import ApprovalGate, ApprovalRejected, ApprovalTimeout
from app.execution.staging import StageGuard, StagingViolation
from app.environment import assert_matches as assert_environment_matches
from app.killswitch.state import halt_reason, is_halted
from app.ledger import DEPLOYABLE, DEPLOYED, CapitalLedgerRepo, TimeLedgerRepo
from app.legal.gate import LegalGate
from app.models.db_models import Execution, Strategy
from app.models.enums import ExecutionStage, ExecutionStatus, ResourceKind
from app.models.strategy import Allocation, AllocationPlan, StrategySpec
from app.tax.estimator import TaxEstimator

REALISED_STEP_KIND = "record_realised_amount"
CAPITAL_TRANSFER_STEP_KIND = "transfer_capital"


class ExecutionBlocked(RuntimeError):
    """A guard refused. Never downgraded to a warning."""


@dataclass
class AllocationResult:
    strategy_key: str
    person: str
    execution_id: str | None
    status: str
    dry_run: bool
    detail: str
    steps: list[dict] = field(default_factory=list)
    rollback: list[dict] = field(default_factory=list)
    realised_pnl_usd: str | None = None

    def as_dict(self) -> dict:
        return {
            "strategy_key": self.strategy_key,
            "person": self.person,
            "execution_id": self.execution_id,
            "status": self.status,
            "dry_run": self.dry_run,
            "detail": self.detail,
            "steps": self.steps,
            "rollback": self.rollback,
            "realised_pnl_usd": self.realised_pnl_usd,
        }


@dataclass
class ExecutionReport:
    stage: str
    dry_run: bool
    results: list[AllocationResult] = field(default_factory=list)

    @property
    def any_failed(self) -> bool:
        return any(
            r.status
            in (
                ExecutionStatus.FAILED.value,
                ExecutionStatus.ROLLED_BACK.value,
                ExecutionStatus.BLOCKED.value,
                ExecutionStatus.REJECTED.value,
            )
            for r in self.results
        )

    @property
    def succeeded_count(self) -> int:
        return sum(1 for r in self.results if r.status == ExecutionStatus.SUCCEEDED.value)

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "dry_run": self.dry_run,
            "succeeded": self.succeeded_count,
            "any_failed": self.any_failed,
            "results": [r.as_dict() for r in self.results],
        }


class ApprovalStepReporter:
    """Gets a step's real outcome from a human via the approval table."""

    def __init__(self, approval_gate: ApprovalGate, *, timeout_s: float | None = None):
        self.gate = approval_gate
        self.timeout_s = timeout_s

    def report(self, step: Step, *, execution_id: str) -> dict:
        approval = self.gate.request(
            subject_kind="execution_step",
            subject_id=f"{execution_id}:{step.id}",
            person=step.person,
            summary=f"[{step.kind}] {step.description}",
            details={
                "step": step.as_dict(),
                "must_report": list(step.expects),
                "how_to_answer": (
                    "Approve with --result key=value for each field in must_report, e.g. "
                    "--result amount_usd=1.50 --result external_ref=TXN123. Reject if the "
                    "step did not happen."
                ),
            },
            expires_in_s=None,
        )
        decided = self.gate.wait_for(approval.id, timeout_s=self.timeout_s)
        result = dict((decided.details or {}).get("result") or {})
        result.setdefault("reported_by", decided.decided_by)
        result.setdefault("detail", decided.decision_note or "")
        return result


class ExecutionEngine:
    def __init__(
        self,
        config: AppConfig,
        session: Session,
        *,
        legal_gate: LegalGate,
        approval_gate: ApprovalGate | None = None,
        adapters: AdapterRegistry | None = None,
        stage_guard: StageGuard | None = None,
        step_reporter: Callable[..., dict] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.config = config
        self.session = session
        self.legal_gate = legal_gate
        self.approvals = approval_gate or ApprovalGate(session)
        self.adapters = adapters or AdapterRegistry()
        self.guard = stage_guard or StageGuard(config, session)
        self.capital = CapitalLedgerRepo(session)
        self.time = TimeLedgerRepo(session, dict(config.time_pool.per_person_hrs))
        self.tax = TaxEstimator(config, session)
        self._reporter = step_reporter or ApprovalStepReporter(self.approvals).report
        self._now = now

    # -- entry point --------------------------------------------------------
    def execute_plan(
        self,
        plan: AllocationPlan,
        specs: dict[str, StrategySpec],
        *,
        stage: ExecutionStage = ExecutionStage.DRY_RUN,
        live: bool = False,
        weeks_completed: int = 0,
    ) -> ExecutionReport:
        dry_run = not live
        report = ExecutionReport(stage=stage.value, dry_run=dry_run)

        if not plan.feasible:
            raise ExecutionBlocked(f"plan is not feasible: {plan.reason}")

        if is_halted(self.session):
            raise ExecutionBlocked(
                f"the kill switch has fired and the halt has not been cleared "
                f"({halt_reason(self.session)}). Nothing executes."
            )

        if live:
            if stage is ExecutionStage.DRY_RUN:
                raise ExecutionBlocked(
                    "live=True was passed with stage=DRY_RUN; choose a real stage "
                    "explicitly rather than executing under a dry-run label"
                )
            # Refuse before writing a single row if this database belongs to the
            # other environment — dev figures must never land in a prod ledger.
            assert_environment_matches(self.session)
            # Missing PAN/bank means gains could not be attributed or paid out.
            self.config.assert_ready_for_execution()

        self.guard.assert_stage_allowed(stage)
        self.guard.assert_capital_allowed(
            stage,
            total_capital_usd=plan.total_capital_usd,
            strategy_count=len(plan.allocations),
        )
        if live:
            self._assert_loss_and_floor(plan.total_capital_usd)

        for allocation in plan.allocations:
            spec = specs.get(allocation.strategy_key)
            if spec is None:
                report.results.append(
                    AllocationResult(
                        strategy_key=allocation.strategy_key,
                        person=allocation.person,
                        execution_id=None,
                        status=ExecutionStatus.BLOCKED.value,
                        dry_run=dry_run,
                        detail="no StrategySpec supplied for this allocation",
                    )
                )
                continue
            report.results.append(
                self._execute_one(
                    spec,
                    allocation,
                    stage=stage,
                    live=live,
                    plan_id=None,
                    weeks_completed=weeks_completed,
                )
            )
        return report

    # -- guards -------------------------------------------------------------
    def _assert_loss_and_floor(self, capital_to_deploy: Decimal) -> None:
        loss_today = self.capital.loss_today(self._now())
        cap = self.guard.daily_loss_cap()
        if loss_today >= cap:
            raise ExecutionBlocked(
                f"daily loss cap reached: {loss_today} USD lost today vs cap {cap} USD"
            )
        holdings = self.capital.total_holdings()
        floor = self.config.agent.minimum_capital_floor_usd
        if holdings <= floor:
            raise ExecutionBlocked(
                f"total holdings {holdings} USD are at or below the capital floor "
                f"{floor} USD; the kill switch should be firing, not the engine executing"
            )
        available = self.capital.deployable()
        if capital_to_deploy > available:
            raise ExecutionBlocked(
                f"plan wants {capital_to_deploy} USD but only {available} USD is "
                f"deployable per the ledger"
            )

    def _recheck_legal(self, spec: StrategySpec) -> None:
        decision = self.legal_gate.decide(spec)
        if decision.hard_blocked:
            raise ExecutionBlocked(f"legal gate: {decision.reason}")
        if decision.requires_human_review:
            latest = self.approvals.latest_for("strategy_legal", spec.strategy_key)
            approved = latest is not None and latest.status == "APPROVED"
            if not approved:
                raise ExecutionBlocked(
                    f"legal gate requires human review for {spec.strategy_key} "
                    f"({decision.status.value}) and no approval is recorded. "
                    f"Conditions to confirm: {list(decision.conditions) or ['none listed']}"
                )

    # -- single allocation --------------------------------------------------
    def _execute_one(
        self,
        spec: StrategySpec,
        allocation: Allocation,
        *,
        stage: ExecutionStage,
        live: bool,
        plan_id: str | None,
        weeks_completed: int,
    ) -> AllocationResult:
        dry_run = not live
        person = allocation.person

        try:
            self._recheck_legal(spec)
            self.config.identity.require_active(person)
        except (ExecutionBlocked, KeyError, ValueError) as exc:
            return AllocationResult(
                strategy_key=spec.strategy_key,
                person=person,
                execution_id=None,
                status=ExecutionStatus.BLOCKED.value,
                dry_run=dry_run,
                detail=str(exc),
            )

        strategy_row = self._upsert_strategy(spec)
        adapter = self.adapters.for_spec(spec, dry_run=dry_run)
        steps = adapter.plan(spec, allocation)

        execution = Execution(
            strategy_id=strategy_row.id,
            plan_id=plan_id,
            person=person,
            stage=stage.value,
            status=ExecutionStatus.PENDING_APPROVAL.value,
            dry_run=dry_run,
            capital_committed_usd=allocation.capital_usd,
            time_committed_hrs=allocation.hours,
            steps=[s.as_dict() for s in steps],
        )
        self.session.add(execution)
        self.session.commit()

        # -- human approval for the execution as a whole --
        if self.guard.requires_approval(stage, weeks_completed):
            try:
                approval = self.approvals.request(
                    subject_kind="execution",
                    subject_id=execution.id,
                    person=person,
                    summary=(
                        f"{'LIVE' if live else 'DRY RUN'} {stage.value}: '{spec.title}' for "
                        f"{person} — deploy {allocation.capital_usd} USD / "
                        f"{allocation.hours} h, expecting {allocation.expected_return_usd} USD"
                    ),
                    details={
                        "strategy_key": spec.strategy_key,
                        "legal_status": spec.legal.status.value,
                        "legal_notes": spec.legal.notes,
                        "provenance": {
                            "source_type": spec.provenance.source_type.value,
                            "source_ref": spec.provenance.source_ref,
                            "observed_at": spec.provenance.observed_at.isoformat(),
                            "observed_by": spec.provenance.observed_by,
                        },
                        "return_basis": spec.raw.get("return_basis"),
                        "confidence": spec.confidence,
                        "steps": [s.as_dict() for s in steps],
                        "caps_applied": {
                            "first_deployment_cap_usd": str(self.guard.first_deployment_cap()),
                            "position_cap_usd": str(self.guard.position_cap()),
                            "daily_loss_cap_usd": str(self.guard.daily_loss_cap()),
                        },
                    },
                    expires_in_s=None,
                )
                execution.approval_id = approval.id
                self.session.commit()
                self.approvals.wait_for(approval.id)
            except (ApprovalRejected, ApprovalTimeout) as exc:
                execution.status = ExecutionStatus.REJECTED.value
                execution.error = str(exc)
                execution.finished_at = self._now()
                self.session.commit()
                return AllocationResult(
                    strategy_key=spec.strategy_key,
                    person=person,
                    execution_id=execution.id,
                    status=execution.status,
                    dry_run=dry_run,
                    detail=str(exc),
                )

        execution.status = ExecutionStatus.RUNNING.value
        execution.started_at = self._now()
        self.session.commit()

        # -- reserve resources --
        try:
            self._reserve(execution, spec, allocation, live=live)
        except (ValueError, StagingViolation) as exc:
            execution.status = ExecutionStatus.BLOCKED.value
            execution.error = str(exc)
            execution.finished_at = self._now()
            self.session.commit()
            return AllocationResult(
                strategy_key=spec.strategy_key,
                person=person,
                execution_id=execution.id,
                status=execution.status,
                dry_run=dry_run,
                detail=str(exc),
            )

        # -- run the steps --
        performed: list[tuple[Step, StepOutcome]] = []
        outcomes: list[dict] = []
        realised: Decimal | None = None
        failure: str | None = None

        for step in steps:
            try:
                human_result = None
                if step.requires_human and not dry_run:
                    human_result = self._reporter(step, execution_id=execution.id)
                outcome = adapter.perform(step, human_result=human_result)
            except (HumanActionRequired, ApprovalRejected, ApprovalTimeout) as exc:
                failure = f"step {step.kind}: {exc}"
                break
            outcomes.append(outcome.as_dict())
            performed.append((step, outcome))
            if not outcome.ok:
                failure = f"step {step.kind} reported failure: {outcome.detail}"
                break
            if step.kind == REALISED_STEP_KIND and outcome.amount_usd is not None:
                realised = outcome.amount_usd

        execution.steps = [
            {**s.as_dict(), "outcome": next((o for o in outcomes if o["step_id"] == s.id), None)}
            for s in steps
        ]

        if failure:
            rollback_log = self._rollback(adapter, performed, execution)
            self._release(execution, spec, allocation, live=live)
            execution.status = ExecutionStatus.ROLLED_BACK.value
            execution.error = failure
            execution.rollback_log = rollback_log
            execution.finished_at = self._now()
            self.session.commit()
            return AllocationResult(
                strategy_key=spec.strategy_key,
                person=person,
                execution_id=execution.id,
                status=execution.status,
                dry_run=dry_run,
                detail=failure,
                steps=execution.steps,
                rollback=rollback_log,
            )

        # -- settle --
        if live and realised is not None:
            self._settle(execution, spec, allocation, realised)
        execution.realised_pnl_usd = (
            None if realised is None else realised - allocation.capital_usd
        )
        execution.status = ExecutionStatus.SUCCEEDED.value
        execution.finished_at = self._now()
        self.session.commit()

        return AllocationResult(
            strategy_key=spec.strategy_key,
            person=person,
            execution_id=execution.id,
            status=execution.status,
            dry_run=dry_run,
            detail=(
                "dry run completed; nothing was moved"
                if dry_run
                else f"completed; realised {realised} USD as reported by a human"
            ),
            steps=execution.steps,
            realised_pnl_usd=(
                None if execution.realised_pnl_usd is None else str(execution.realised_pnl_usd)
            ),
        )

    # -- resource bookkeeping ----------------------------------------------
    def _reserve(
        self, execution: Execution, spec: StrategySpec, allocation: Allocation, *, live: bool
    ) -> None:
        """Move capital into DEPLOYED and commit hours. Dry runs reserve nothing."""
        if not live:
            return
        if spec.resource_kind is ResourceKind.CAPITAL and allocation.capital_usd > 0:
            self.capital.move(
                person=allocation.person,
                amount_usd=allocation.capital_usd,
                from_bucket=DEPLOYABLE,
                to_bucket=DEPLOYED,
                reason=f"deploy into {spec.strategy_key}",
                execution_id=execution.id,
            )
        if spec.resource_kind is ResourceKind.TIME and allocation.hours > 0:
            self.time.commit_hours(
                person=allocation.person,
                hours=allocation.hours,
                reason=f"committed to {spec.strategy_key}",
                execution_id=execution.id,
            )
        self.session.commit()

    def _release(
        self, execution: Execution, spec: StrategySpec, allocation: Allocation, *, live: bool
    ) -> None:
        """Undo the reservation after a failure, to the extent it is undoable."""
        if not live:
            return
        if spec.resource_kind is ResourceKind.CAPITAL and allocation.capital_usd > 0:
            deployed = self.capital.balance(bucket=DEPLOYED)
            recoverable = min(deployed, allocation.capital_usd)
            if recoverable > 0:
                self.capital.move(
                    person=allocation.person,
                    amount_usd=recoverable,
                    from_bucket=DEPLOYED,
                    to_bucket=DEPLOYABLE,
                    reason=f"rollback of {spec.strategy_key}",
                    execution_id=execution.id,
                )
        if spec.resource_kind is ResourceKind.TIME and allocation.hours > 0:
            # Hours already spent are gone; only unspent reservation is released.
            self.time.release_hours(
                person=allocation.person,
                hours=allocation.hours,
                reason=f"released unspent reservation for {spec.strategy_key}",
                execution_id=execution.id,
            )
        self.session.commit()

    def _settle(
        self,
        execution: Execution,
        spec: StrategySpec,
        allocation: Allocation,
        realised: Decimal,
    ) -> None:
        """Bring the position back as cash and record the tax estimate."""
        if spec.resource_kind is ResourceKind.CAPITAL and allocation.capital_usd > 0:
            deployed = self.capital.balance(bucket=DEPLOYED)
            principal = min(deployed, allocation.capital_usd)
            if principal > 0:
                self.capital.move(
                    person=allocation.person,
                    amount_usd=principal,
                    from_bucket=DEPLOYED,
                    to_bucket=DEPLOYABLE,
                    reason=f"principal returned from {spec.strategy_key}",
                    execution_id=execution.id,
                )
            gain = realised - allocation.capital_usd
        else:
            gain = realised

        if gain > 0:
            self.capital.record_income(
                person=allocation.person,
                gross_usd=gain,
                tax_reserve_pct=self.config.capital_pool.reserved_for_taxes_pct,
                reason=f"income from {spec.strategy_key}",
                execution_id=execution.id,
            )
            self.tax.record_event(
                person=allocation.person,
                jurisdiction=spec.jurisdiction,
                gross_usd=gain,
                event_type=f"{spec.scanner}:{spec.raw.get('kind', spec.resource_kind.value)}",
                execution_id=execution.id,
            )
        elif gain < 0:
            shortfall = -gain
            available = self.capital.balance(bucket=DEPLOYABLE)
            self.capital.debit(
                person=allocation.person,
                amount_usd=min(shortfall, available),
                reason=f"realised loss on {spec.strategy_key}",
                bucket=DEPLOYABLE,
                execution_id=execution.id,
            )
        self.session.commit()

    # -- rollback -----------------------------------------------------------
    def _rollback(
        self, adapter, performed: list[tuple[Step, StepOutcome]], execution: Execution
    ) -> list[dict]:
        log: list[dict] = []
        for step, _outcome in reversed(performed):
            try:
                human_result = None
                if step.requires_human and not execution.dry_run and step.reversible:
                    human_result = self._reporter(step, execution_id=execution.id)
                result = adapter.rollback(step, human_result=human_result)
                log.append(result.as_dict())
            except Exception as exc:  # a failed rollback must be visible, not swallowed
                log.append(
                    {
                        "step_id": step.id,
                        "ok": False,
                        "detail": (
                            f"ROLLBACK FAILED for {step.kind}: {exc}. NEEDS HUMAN ATTENTION: "
                            f"{step.rollback_description or 'no rollback path documented'}"
                        ),
                    }
                )
        return log

    # -- persistence helper -------------------------------------------------
    def _upsert_strategy(self, spec: StrategySpec) -> Strategy:
        from sqlalchemy import select

        row = self.session.execute(
            select(Strategy).where(
                Strategy.strategy_key == spec.strategy_key, Strategy.person == spec.person
            )
        ).scalar_one_or_none()
        payload = {
            "title": spec.title,
            "scanner": spec.scanner,
            "source_type": spec.provenance.source_type.value,
            "source_ref": spec.provenance.source_ref,
            "observed_at": spec.provenance.observed_at,
            "observed_by": spec.provenance.observed_by,
            "resource_kind": spec.resource_kind.value,
            "capital_required_usd": spec.capital_required_usd,
            "time_required_hrs": spec.time_required_hrs,
            "expected_return_usd": spec.expected_return_usd,
            "return_stddev_usd": spec.return_stddev_usd,
            "horizon_days": spec.horizon_days,
            "confidence": Decimal(str(spec.confidence)),
            "jurisdiction": spec.jurisdiction,
            "legal_status": spec.legal.status.value,
            "legal_notes": spec.legal.notes,
            "legal_reviewed_by": spec.legal.reviewed_by,
            "legal_reviewed_at": spec.legal.reviewed_at,
            "status": spec.status.value,
            "expires_at": spec.expires_at,
            "raw": spec.raw,
        }
        if row is None:
            row = Strategy(strategy_key=spec.strategy_key, person=spec.person, **payload)
            self.session.add(row)
        else:
            for key, value in payload.items():
                setattr(row, key, value)
        self.session.flush()
        return row
