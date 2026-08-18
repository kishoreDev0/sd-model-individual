"""Phase 5 — the kill switch daemon.

Triggers (any one is sufficient):

* ``HARD_DEADLINE``        — now >= agent.hard_deadline
* ``CAPITAL_FLOOR_BREACH`` — total holdings <= agent.minimum_capital_floor_usd
* ``NO_VIABLE_STRATEGY``   — N consecutive weekly cycles found no feasible plan
* ``MANUAL``               — a human fired it

On firing, in this order: record the halt (so nothing new can start mid
teardown), revoke API keys, close positions, withdraw funds, generate the tax
report, alert the humans, then stay halted.

Testability is a design requirement, not an afterthought:

* :meth:`evaluate` is pure — it takes the clock as an injected callable and reads
  only the database, so a fake deadline or a fake floor breach is one line.
* Actions are injected objects. Pass doubles and assert each was called.
* :meth:`fire` returns a :class:`FireReport` and writes one ``kill_switch_log``
  row; nothing is hidden in print statements.

See tests/test_killswitch.py for the end-to-end sandbox run.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.killswitch.actions import (
    FAILED,
    ActionResult,
    KillSwitchAction,
    default_actions,
)
from app.killswitch.state import is_halted
from app.ledger import CapitalLedgerRepo
from app.models.db_models import CycleRun, KillSwitchLog
from app.models.enums import KillSwitchTrigger


@dataclass
class Conditions:
    now: datetime
    deadline: datetime
    seconds_to_deadline: float
    total_holdings_usd: Decimal
    capital_floor_usd: Decimal
    consecutive_infeasible_weeks: int
    infeasible_week_limit: int
    already_halted: bool
    ever_funded: bool = False

    @property
    def deadline_breached(self) -> bool:
        return self.now >= self.deadline

    @property
    def floor_breached(self) -> bool:
        # An unfunded agent has 0 holdings, which is not a breach — it has simply
        # not started. Requiring ``ever_funded`` stops a fresh install from
        # halting itself before the humans have deposited anything.
        return self.ever_funded and self.total_holdings_usd <= self.capital_floor_usd

    @property
    def no_viable_strategy(self) -> bool:
        return self.consecutive_infeasible_weeks >= self.infeasible_week_limit

    def trigger(self) -> KillSwitchTrigger | None:
        if self.deadline_breached:
            return KillSwitchTrigger.HARD_DEADLINE
        if self.floor_breached:
            return KillSwitchTrigger.CAPITAL_FLOOR_BREACH
        if self.no_viable_strategy:
            return KillSwitchTrigger.NO_VIABLE_STRATEGY
        return None

    def as_dict(self) -> dict:
        return {
            "now": self.now.isoformat(),
            "deadline": self.deadline.isoformat(),
            "seconds_to_deadline": self.seconds_to_deadline,
            "deadline_breached": self.deadline_breached,
            "total_holdings_usd": str(self.total_holdings_usd),
            "capital_floor_usd": str(self.capital_floor_usd),
            "ever_funded": self.ever_funded,
            "floor_breached": self.floor_breached,
            "consecutive_infeasible_weeks": self.consecutive_infeasible_weeks,
            "infeasible_week_limit": self.infeasible_week_limit,
            "no_viable_strategy": self.no_viable_strategy,
            "already_halted": self.already_halted,
            "trigger": self.trigger().value if self.trigger() else None,
        }


@dataclass
class FireReport:
    trigger: str
    conditions: dict
    actions: list[ActionResult] = field(default_factory=list)
    log_id: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.actions) and all(a.ok for a in self.actions)

    @property
    def outstanding_human_steps(self) -> list[str]:
        return [item for a in self.actions for item in a.human_checklist]

    def as_dict(self) -> dict:
        return {
            "trigger": self.trigger,
            "ok": self.ok,
            "log_id": self.log_id,
            "conditions": self.conditions,
            "actions": [a.as_dict() for a in self.actions],
            "outstanding_human_steps": self.outstanding_human_steps,
        }


class KillSwitchDaemon:
    def __init__(
        self,
        config: AppConfig,
        session: Session,
        *,
        actions: list[KillSwitchAction] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.config = config
        self.session = session
        self.actions = actions if actions is not None else default_actions(config, session)
        self._now = now

    # -- evaluation ---------------------------------------------------------
    def consecutive_infeasible_weeks(self) -> int:
        rows = list(
            self.session.execute(
                select(CycleRun).order_by(CycleRun.week_start.desc())
            ).scalars()
        )
        count = 0
        for row in rows:
            if row.plan_feasible:
                break
            count += 1
        return count

    def evaluate(self) -> Conditions:
        now = self._now()
        deadline = self.config.agent.hard_deadline
        ledger = CapitalLedgerRepo(self.session)
        return Conditions(
            now=now,
            deadline=deadline,
            seconds_to_deadline=(deadline - now).total_seconds(),
            total_holdings_usd=ledger.total_holdings(),
            capital_floor_usd=self.config.agent.minimum_capital_floor_usd,
            ever_funded=ledger.ever_funded(),
            consecutive_infeasible_weeks=self.consecutive_infeasible_weeks(),
            infeasible_week_limit=self.config.agent.no_viable_strategy_weeks,
            already_halted=is_halted(self.session),
        )

    # -- firing -------------------------------------------------------------
    def fire(self, trigger: KillSwitchTrigger, conditions: Conditions | None = None) -> FireReport:
        conditions = conditions or self.evaluate()
        snapshot = conditions.as_dict()

        # Record the halt FIRST so no execution can start while we unwind.
        log = KillSwitchLog(
            trigger=trigger.value,
            fired=True,
            condition_snapshot=snapshot,
            actions=[],
            succeeded=None,
            detail="firing — actions in progress",
            occurred_at=self._now(),
        )
        self.session.add(log)
        self.session.commit()

        report = FireReport(trigger=trigger.value, conditions=snapshot, log_id=log.id)
        for action in self.actions:
            try:
                result = action.perform(trigger=trigger.value, snapshot=snapshot)
            except Exception as exc:  # an action must never abort the teardown
                result = ActionResult(
                    name=getattr(action, "name", action.__class__.__name__),
                    mode=FAILED,
                    ok=False,
                    detail=f"action raised {type(exc).__name__}: {exc}",
                )
            report.actions.append(result)
            log.actions = [a.as_dict() for a in report.actions]
            self.session.commit()

        log.succeeded = report.ok
        log.detail = (
            f"{trigger.value}: {len(report.actions)} action(s), "
            f"{'all ok' if report.ok else 'ONE OR MORE FAILED'}, "
            f"{len(report.outstanding_human_steps)} human step(s) outstanding"
        )
        self.session.commit()
        return report

    # -- loop ---------------------------------------------------------------
    def run_once(self) -> tuple[Conditions, FireReport | None]:
        conditions = self.evaluate()
        if conditions.already_halted:
            return conditions, None
        trigger = conditions.trigger()
        if trigger is None:
            # Log the healthy evaluation too, so silence is distinguishable from
            # a daemon that was never running.
            self.session.add(
                KillSwitchLog(
                    trigger=None,
                    fired=False,
                    condition_snapshot=conditions.as_dict(),
                    actions=[],
                    succeeded=True,
                    detail="evaluated: no trigger",
                    occurred_at=conditions.now,
                )
            )
            self.session.commit()
            return conditions, None
        return conditions, self.fire(trigger, conditions)

    def run_forever(
        self, interval_s: float = 300.0, sleep: Callable[[float], None] | None = None
    ) -> None:  # pragma: no cover - operational loop
        import time

        sleep = sleep or time.sleep
        while True:
            _, report = self.run_once()
            if report is not None:
                return
            sleep(interval_s)
