"""Capital and time ledgers.

Both are append-only. Balances are always derived by summing rows, never stored
and mutated, so the audit trail and the balance cannot disagree.

The two ledgers share no conversion function. There is deliberately no
``hours_to_usd`` or ``usd_to_hours`` anywhere in this module: labour hours are
not deployable capital, and the only thing that turns one into the other is a
completed execution that credits real money received.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.db_models import CapitalLedger, Execution, TimeLedger
from app.models.enums import LedgerDirection

DEPLOYABLE = "DEPLOYABLE"  # cash we may plan against
DEPLOYED = "DEPLOYED"  # cash currently sitting in a position/at a provider
TAX_RESERVE = "TAX_RESERVE"  # ring-fenced; the solver may never see it
WITHDRAWN = "WITHDRAWN"  # sent to a person's own bank; out of the agent's reach
BUCKETS = (DEPLOYABLE, DEPLOYED, TAX_RESERVE, WITHDRAWN)
MONEY_Q = Decimal("0.0001")


def week_start(moment: datetime | None = None) -> datetime:
    """Monday 00:00 UTC of the moment's week."""
    moment = moment or datetime.now(timezone.utc)
    monday = moment.date() - timedelta(days=moment.weekday())
    return datetime.combine(monday, time.min, tzinfo=timezone.utc)


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


class CapitalLedgerRepo:
    def __init__(self, session: Session):
        self.session = session

    # -- writes -------------------------------------------------------------
    def credit(
        self,
        *,
        person: str,
        amount_usd: Decimal,
        reason: str,
        bucket: str = DEPLOYABLE,
        execution_id: str | None = None,
        external_ref: str | None = None,
        occurred_at: datetime | None = None,
    ) -> CapitalLedger:
        return self._write(
            LedgerDirection.CREDIT,
            person=person,
            amount_usd=amount_usd,
            reason=reason,
            bucket=bucket,
            execution_id=execution_id,
            external_ref=external_ref,
            occurred_at=occurred_at,
        )

    def debit(
        self,
        *,
        person: str,
        amount_usd: Decimal,
        reason: str,
        bucket: str = DEPLOYABLE,
        execution_id: str | None = None,
        external_ref: str | None = None,
        occurred_at: datetime | None = None,
    ) -> CapitalLedger:
        available = self.balance(bucket=bucket)
        if amount_usd > available:
            raise ValueError(
                f"refusing to debit {amount_usd} USD from {bucket}: only {available} "
                f"available. The ledger is the authority on what exists."
            )
        return self._write(
            LedgerDirection.DEBIT,
            person=person,
            amount_usd=amount_usd,
            reason=reason,
            bucket=bucket,
            execution_id=execution_id,
            external_ref=external_ref,
            occurred_at=occurred_at,
        )

    def _write(self, direction: LedgerDirection, **kw) -> CapitalLedger:
        amount = _d(kw.pop("amount_usd"))
        if amount < 0:
            raise ValueError("ledger amounts are unsigned; use credit() or debit()")
        row = CapitalLedger(
            direction=direction.value,
            amount_usd=amount.quantize(MONEY_Q),
            occurred_at=kw.pop("occurred_at", None) or datetime.now(timezone.utc),
            **kw,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def record_income(
        self,
        *,
        person: str,
        gross_usd: Decimal,
        tax_reserve_pct: Decimal,
        reason: str,
        execution_id: str | None = None,
        external_ref: str | None = None,
    ) -> tuple[CapitalLedger, CapitalLedger | None]:
        """Split real income into a tax reserve and deployable capital.

        The reserve is ring-fenced in its own bucket so the solver can never plan
        against money that is owed to a tax authority.
        """
        gross = _d(gross_usd)
        reserve = (gross * _d(tax_reserve_pct)).quantize(MONEY_Q)
        deployable = gross - reserve
        deployable_row = self.credit(
            person=person,
            amount_usd=deployable,
            reason=f"{reason} (net of {tax_reserve_pct} tax reserve)",
            bucket=DEPLOYABLE,
            execution_id=execution_id,
            external_ref=external_ref,
        )
        reserve_row = None
        if reserve > 0:
            reserve_row = self.credit(
                person=person,
                amount_usd=reserve,
                reason=f"{reason} — tax reserve (estimate, not a filed figure)",
                bucket=TAX_RESERVE,
                execution_id=execution_id,
                external_ref=external_ref,
            )
        return deployable_row, reserve_row

    # -- reads --------------------------------------------------------------
    def balance(self, *, bucket: str = DEPLOYABLE, person: str | None = None) -> Decimal:
        def total(direction: LedgerDirection) -> Decimal:
            stmt = select(func.coalesce(func.sum(CapitalLedger.amount_usd), 0)).where(
                CapitalLedger.direction == direction.value,
                CapitalLedger.bucket == bucket,
            )
            if person:
                stmt = stmt.where(CapitalLedger.person == person)
            return _d(self.session.execute(stmt).scalar())

        return (total(LedgerDirection.CREDIT) - total(LedgerDirection.DEBIT)).quantize(MONEY_Q)

    def deployable(self) -> Decimal:
        return self.balance(bucket=DEPLOYABLE)

    def deployed(self) -> Decimal:
        return self.balance(bucket=DEPLOYED)

    def tax_reserve(self) -> Decimal:
        return self.balance(bucket=TAX_RESERVE)

    def total_holdings(self) -> Decimal:
        """Everything the pair holds: cash, open positions, and the tax reserve.

        The capital floor is measured against this, not against deployable cash —
        money sitting in a position is not lost, and conversely a fat tax reserve
        must not mask the fact that the working capital is gone.

        WITHDRAWN is deliberately excluded: once funds are in a person's own bank
        they are out of the agent's reach and are not working capital. (After a
        kill-switch withdrawal this figure therefore goes to ~0, which is correct
        — the system is already halted at that point.)
        """
        return (self.deployable() + self.deployed() + self.tax_reserve()).quantize(MONEY_Q)

    def move(
        self,
        *,
        person: str,
        amount_usd: Decimal,
        from_bucket: str,
        to_bucket: str,
        reason: str,
        execution_id: str | None = None,
        external_ref: str | None = None,
    ) -> tuple[CapitalLedger, CapitalLedger]:
        """Transfer between buckets as a debit/credit pair. Total holdings unchanged."""
        if from_bucket == to_bucket:
            raise ValueError("from_bucket and to_bucket must differ")
        out = self.debit(
            person=person,
            amount_usd=amount_usd,
            reason=f"{reason} (-> {to_bucket})",
            bucket=from_bucket,
            execution_id=execution_id,
            external_ref=external_ref,
        )
        into = self.credit(
            person=person,
            amount_usd=amount_usd,
            reason=f"{reason} (<- {from_bucket})",
            bucket=to_bucket,
            execution_id=execution_id,
            external_ref=external_ref,
        )
        return out, into

    def ever_funded(self) -> bool:
        """True once any money has ever been credited.

        The capital floor is only meaningful after the humans have actually put
        money in. Before that, holdings are legitimately 0 and must not be read
        as "we lost everything".
        """
        return (
            self.session.execute(
                select(CapitalLedger.id)
                .where(CapitalLedger.direction == LedgerDirection.CREDIT.value)
                .limit(1)
            ).first()
            is not None
        )

    def balances_by_person(self, bucket: str = DEPLOYABLE) -> dict[str, Decimal]:
        rows = self.session.execute(
            select(
                CapitalLedger.person,
                CapitalLedger.direction,
                func.coalesce(func.sum(CapitalLedger.amount_usd), 0),
            )
            .where(CapitalLedger.bucket == bucket)
            .group_by(CapitalLedger.person, CapitalLedger.direction)
        ).all()
        out: dict[str, Decimal] = {}
        for person, direction, total in rows:
            delta = _d(total) if direction == LedgerDirection.CREDIT.value else -_d(total)
            out[person] = out.get(person, Decimal("0")) + delta
        return {k: v.quantize(MONEY_Q) for k, v in out.items()}

    def realised_pnl_since(self, since: datetime) -> Decimal:
        """Sum of realised P&L on executions finished since ``since``.

        Used for the daily loss cap. Negative means a net loss.
        """
        rows = self.session.execute(
            select(func.coalesce(func.sum(Execution.realised_pnl_usd), 0)).where(
                Execution.finished_at.is_not(None), Execution.finished_at >= since
            )
        ).scalar()
        return _d(rows).quantize(MONEY_Q)

    def loss_today(self, now: datetime | None = None) -> Decimal:
        """Positive number: how much has been lost today. 0 if net up."""
        now = now or datetime.now(timezone.utc)
        midnight = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
        pnl = self.realised_pnl_since(midnight)
        return -pnl if pnl < 0 else Decimal("0")


class TimeLedgerRepo:
    def __init__(self, session: Session, per_person_weekly_hrs: dict[str, Decimal]):
        self.session = session
        self.per_person_weekly_hrs = per_person_weekly_hrs

    def commit_hours(
        self,
        *,
        person: str,
        hours: Decimal,
        reason: str,
        execution_id: str | None = None,
        when: datetime | None = None,
    ) -> TimeLedger:
        hours = _d(hours)
        available = self.available(person, when=when)
        if hours > available:
            raise ValueError(
                f"{person} has {available}h left this week; refusing to commit {hours}h"
            )
        row = TimeLedger(
            person=person,
            direction=LedgerDirection.DEBIT.value,
            hours=hours,
            week_start=week_start(when),
            reason=reason,
            execution_id=execution_id,
            occurred_at=when or datetime.now(timezone.utc),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def release_hours(
        self, *, person: str, hours: Decimal, reason: str, execution_id: str | None = None
    ) -> TimeLedger:
        """Give hours back — e.g. a rolled-back execution that never ran."""
        row = TimeLedger(
            person=person,
            direction=LedgerDirection.CREDIT.value,
            hours=_d(hours),
            week_start=week_start(),
            reason=reason,
            execution_id=execution_id,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def consumed(self, person: str, when: datetime | None = None) -> Decimal:
        ws = week_start(when)
        rows = self.session.execute(
            select(TimeLedger.direction, func.coalesce(func.sum(TimeLedger.hours), 0))
            .where(TimeLedger.person == person, TimeLedger.week_start == ws)
            .group_by(TimeLedger.direction)
        ).all()
        total = Decimal("0")
        for direction, hours in rows:
            total += _d(hours) if direction == LedgerDirection.DEBIT.value else -_d(hours)
        return total

    def available(self, person: str, when: datetime | None = None) -> Decimal:
        budget = self.per_person_weekly_hrs.get(person, Decimal("0"))
        return budget - self.consumed(person, when=when)

    def available_all(self, when: datetime | None = None) -> dict[str, Decimal]:
        return {p: self.available(p, when=when) for p in self.per_person_weekly_hrs}
