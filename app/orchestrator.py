"""Phase 6 — the orchestrator.

One weekly cycle: kill-switch check -> scan -> legal gate -> solve -> execute.

Human checkpoints:

* The kill switch is evaluated **first**. If it fires, the cycle stops there.
* Every strategy the legal gate does not clear gets a pending approval row and is
  excluded from this cycle. It re-enters only once a human has approved it.
* Every execution pauses for approval. Lowering
  ``orchestrator.approve_every_execution`` in config has **no effect** unless all
  three hold: the flag is false, at least ``mandatory_approval_weeks`` cycles are
  complete, and the operator passed ``audit_log_reviewed=True`` (the CLI's
  ``--i-have-reviewed-the-audit-log``). Otherwise approval stays forced and the
  cycle report says why.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.execution.approval import ApprovalGate
from app.execution.engine import ExecutionBlocked, ExecutionEngine, ExecutionReport
from app.execution.staging import StageGuard
from app.environment import assert_matches as assert_environment_matches
from app.environment import describe as describe_environment
from app.killswitch.daemon import KillSwitchDaemon
from app.ledger import (
    DEPLOYABLE,
    TAX_RESERVE,
    CapitalLedgerRepo,
    TimeLedgerRepo,
    week_start,
)
from app.legal.gate import LegalGate
from app.models.db_models import CycleRun
from app.models.enums import ExecutionStage, StrategyStatus
from app.models.strategy import AllocationPlan, StrategySpec
from app.scanners.registry import run_all
from app.solver.allocator import ConstraintSolver, ResourcePools

LEGAL_APPROVAL_KIND = "strategy_legal"


@dataclass
class CycleReport:
    week_start: str
    halted: bool = False
    halt_detail: str | None = None
    scans: list[dict] = field(default_factory=list)
    gated: list[dict] = field(default_factory=list)
    pending_legal_approvals: list[str] = field(default_factory=list)
    plan: dict | None = None
    execution: dict | None = None
    stage: str = ExecutionStage.DRY_RUN.value
    approval_forced: bool = True
    approval_note: str = ""
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "week_start": self.week_start,
            "halted": self.halted,
            "halt_detail": self.halt_detail,
            "stage": self.stage,
            "approval_forced": self.approval_forced,
            "approval_note": self.approval_note,
            "scans": self.scans,
            "gated": self.gated,
            "pending_legal_approvals": self.pending_legal_approvals,
            "plan": self.plan,
            "execution": self.execution,
            "notes": self.notes,
        }


class Orchestrator:
    def __init__(
        self,
        config: AppConfig,
        session: Session,
        *,
        legal_gate: LegalGate | None = None,
        engine: ExecutionEngine | None = None,
        killswitch: KillSwitchDaemon | None = None,
        audit_log_reviewed: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.config = config
        self.session = session
        self.legal_gate = legal_gate or LegalGate(config)
        self.approvals = ApprovalGate(session)
        self.killswitch = killswitch or KillSwitchDaemon(config, session, now=now)
        self.capital = CapitalLedgerRepo(session)
        self.time = TimeLedgerRepo(session, dict(config.time_pool.per_person_hrs))
        self.solver = ConstraintSolver(config)
        self.audit_log_reviewed = audit_log_reviewed
        self._now = now
        self.guard = StageGuard(config, session, force_approval=self._approval_forced())
        self.engine = engine or ExecutionEngine(
            config,
            session,
            legal_gate=self.legal_gate,
            approval_gate=self.approvals,
            stage_guard=self.guard,
            now=now,
        )

    # -- checkpoints --------------------------------------------------------
    def weeks_completed(self) -> int:
        return int(self.session.execute(select(func.count(CycleRun.id))).scalar() or 0)

    def _approval_forced(self) -> bool:
        if self.config.orchestrator.approve_every_execution:
            return True
        if self.weeks_completed() < self.config.orchestrator.mandatory_approval_weeks:
            return True
        return not self.audit_log_reviewed

    def approval_note(self) -> str:
        weeks = self.weeks_completed()
        mandatory = self.config.orchestrator.mandatory_approval_weeks
        if self.config.orchestrator.approve_every_execution:
            return "approve_every_execution is true in config; every execution pauses."
        if weeks < mandatory:
            return (
                f"config asks to skip approvals but only {weeks} of {mandatory} mandatory "
                f"cycles are complete — approval stays forced."
            )
        if not self.audit_log_reviewed:
            return (
                f"{weeks} cycles complete, but the audit log has not been marked reviewed. "
                f"Pass --i-have-reviewed-the-audit-log to actually lower the gate."
            )
        return (
            f"approvals relaxed: {weeks} cycles complete and the audit log was marked "
            f"reviewed by the operator. Staging-stage runs still require approval."
        )

    # -- one cycle ----------------------------------------------------------
    def run_cycle(
        self,
        *,
        live: bool = False,
        stage: ExecutionStage = ExecutionStage.DRY_RUN,
    ) -> CycleReport:
        assert_environment_matches(self.session)
        ws = week_start(self._now())
        report = CycleReport(
            week_start=ws.isoformat(),
            stage=stage.value,
            approval_forced=self._approval_forced(),
            approval_note=self.approval_note(),
        )

        # 1. kill switch, before anything else
        conditions, fire = self.killswitch.run_once()
        if fire is not None or conditions.already_halted:
            report.halted = True
            report.halt_detail = (
                fire.as_dict() if fire is not None else "halt already in force"
            )
            report.notes.append("cycle aborted: the kill switch is in control")
            return report

        # 2. scan
        results = run_all(self.config, self.capital.deployable())
        report.scans = [r.summary() for r in results]
        specs: list[StrategySpec] = [s for r in results for s in r.specs]

        # 3. legal gate — nothing proceeds on an unreviewed classification
        cleared: list[StrategySpec] = []
        for spec, decision in self.legal_gate.gate_all(specs):
            entry = decision.as_dict()
            if decision.hard_blocked:
                entry["outcome"] = "HARD_BLOCKED"
            elif decision.requires_human_review:
                existing = self.approvals.latest_for(LEGAL_APPROVAL_KIND, spec.strategy_key)
                if existing is not None and existing.status == "APPROVED":
                    entry["outcome"] = "HUMAN_APPROVED"
                    cleared.append(spec.model_copy(update={"status": StrategyStatus.APPROVED}))
                elif existing is not None and existing.status == "PENDING":
                    entry["outcome"] = "AWAITING_HUMAN"
                    report.pending_legal_approvals.append(existing.id)
                elif existing is not None and existing.status in ("REJECTED", "EXPIRED"):
                    entry["outcome"] = f"HUMAN_{existing.status}"
                else:
                    approval = self.approvals.request(
                        subject_kind=LEGAL_APPROVAL_KIND,
                        subject_id=spec.strategy_key,
                        person=spec.person,
                        summary=(
                            f"Legal review needed ({decision.status.value}): '{spec.title}' "
                            f"for {spec.person} in {spec.jurisdiction}"
                        ),
                        details={
                            "reason": decision.reason,
                            "conditions_to_confirm": list(decision.conditions),
                            "citations": list(decision.citations),
                            "disclaimer": decision.disclaimer,
                            "provenance": spec.provenance.source_ref,
                        },
                        expires_in_s=None,
                    )
                    entry["outcome"] = "APPROVAL_REQUESTED"
                    report.pending_legal_approvals.append(approval.id)
            else:
                entry["outcome"] = "CLEAR"
                cleared.append(spec)
            report.gated.append(entry)

        # 4. solve
        pools = ResourcePools(
            deployable_capital_usd=self.capital.deployable(),
            hours_by_person=self.time.available_all(self._now()),
            total_hours_cap=min(
                self.config.time_pool.weekly_hrs, self.config.agent.max_weekly_time_hrs
            ),
            capital_by_person=None,
        )
        if not cleared:
            plan = AllocationPlan(
                feasible=False,
                solver_status="NO_CLEARED_STRATEGIES",
                reason=(
                    f"{len(specs)} strategy(ies) found, none legally cleared; "
                    f"{len(report.pending_legal_approvals)} awaiting human review"
                ),
            )
        else:
            plan = self.solver.solve(cleared, pools, stage=stage)
        report.plan = plan.summary()

        # 5. record the cycle (drives the no-viable-strategy kill trigger)
        self._record_cycle(ws, len(specs), len(cleared), plan)

        # 6. execute
        if plan.feasible:
            specs_by_key = {s.strategy_key: s for s in cleared}
            try:
                exec_report: ExecutionReport = self.engine.execute_plan(
                    plan,
                    specs_by_key,
                    stage=stage,
                    live=live,
                    weeks_completed=self.weeks_completed(),
                )
                report.execution = exec_report.as_dict()
                self._update_cycle(ws, exec_report.succeeded_count)
            except ExecutionBlocked as exc:
                report.notes.append(f"execution blocked: {exc}")
        else:
            report.notes.append(f"nothing executed: {plan.reason}")

        return report

    # -- cycle bookkeeping --------------------------------------------------
    def _record_cycle(
        self, ws: datetime, found: int, cleared: int, plan: AllocationPlan
    ) -> CycleRun:
        row = self.session.execute(
            select(CycleRun).where(CycleRun.week_start == ws)
        ).scalar_one_or_none()
        if row is None:
            row = CycleRun(week_start=ws)
            self.session.add(row)
        row.strategies_found = found
        row.strategies_cleared = cleared
        row.plan_feasible = plan.feasible
        row.notes = plan.reason
        row.summary = plan.summary()
        self.session.commit()
        return row

    def _update_cycle(self, ws: datetime, executions_started: int) -> None:
        row = self.session.execute(
            select(CycleRun).where(CycleRun.week_start == ws)
        ).scalar_one_or_none()
        if row is not None:
            row.executions_started = executions_started
            self.session.commit()

    # -- status -------------------------------------------------------------
    def status(self) -> dict:
        conditions = self.killswitch.evaluate()
        return {
            "deployment": describe_environment(self.session),
            "weeks_completed": self.weeks_completed(),
            "approval_forced": self._approval_forced(),
            "approval_note": self.approval_note(),
            "highest_permitted_stage": self.guard.highest_permitted_stage().value,
            "track_record": self.guard.track_record().as_dict(),
            "capital": {
                "deployable_usd": str(self.capital.deployable()),
                "deployed_usd": str(self.capital.deployed()),
                "tax_reserve_usd": str(self.capital.tax_reserve()),
                "total_holdings_usd": str(self.capital.total_holdings()),
                "loss_today_usd": str(self.capital.loss_today(self._now())),
            },
            "hours_available": {
                k: str(v) for k, v in self.time.available_all(self._now()).items()
            },
            "kill_switch": conditions.as_dict(),
            "pending_approvals": [
                {
                    "id": a.id,
                    "kind": a.subject_kind,
                    "subject": a.subject_id,
                    "person": a.person,
                    "summary": a.summary,
                }
                for a in self.approvals.pending()
            ],
            "legal_gate": self.legal_gate.health(),
        }


def bootstrap_capital(
    config: AppConfig, session: Session, *, funded_by: str, per_person_usd: Decimal | None = None
) -> dict:
    """Seed the ledger with the real starting capital the humans actually put in.

    This is the one place a config number becomes a ledger row, and it is an
    explicit operator action — the agent never credits itself money.
    """
    ledger = CapitalLedgerRepo(session)
    if ledger.total_holdings() > 0:
        raise ValueError(
            f"the ledger already holds {ledger.total_holdings()} USD; refusing to seed twice"
        )
    people = [p for p in config.identity.people if p.active]
    total = config.capital_pool.starting_usd
    share = per_person_usd if per_person_usd is not None else (total / len(people))
    reserve_pct = config.capital_pool.reserved_for_taxes_pct
    # Contributed capital is NOT income and generates no tax event. The reserve
    # split here only ring-fences the share of the pool the operator does not
    # want the solver to plan against.
    for person in people:
        reserve = (share * reserve_pct).quantize(Decimal("0.0001"))
        ledger.credit(
            person=person.name,
            amount_usd=share - reserve,
            reason=f"initial capital contributed by {funded_by} (not income)",
            bucket=DEPLOYABLE,
        )
        if reserve > 0:
            ledger.credit(
                person=person.name,
                amount_usd=reserve,
                reason=(
                    f"initial capital contributed by {funded_by} — held back as tax "
                    f"reserve per config ({reserve_pct}); not a computed liability"
                ),
                bucket=TAX_RESERVE,
            )
    session.commit()
    return {
        "deployable_usd": str(ledger.deployable()),
        "tax_reserve_usd": str(ledger.tax_reserve()),
        "total_holdings_usd": str(ledger.total_holdings()),
    }
