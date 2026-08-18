"""Execution adapters — how a strategy actually gets carried out.

Honest inventory of what exists today: **nothing in this system can move money by
itself.** There is no bank API, no broker API and no exchange integration, so
every real-world step is performed by a human who then reports what actually
happened. That reported outcome is what gets written to the ledger.

Adapters therefore come in two flavours:

``DryRunAdapter``
    Records the intent and touches nothing. The default.

``HumanPerformedAdapter``
    Produces an ordered, explicit instruction list for a named person, and
    consumes the outcome that person reports back (amount actually received,
    external reference). It never assumes a step succeeded.

If you later integrate a real API, add an adapter here whose ``perform`` calls
it — and keep ``rollback`` honest about what can and cannot be undone.
"""

from __future__ import annotations

import abc
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from app.models.enums import ResourceKind
from app.models.strategy import Allocation, StrategySpec


class HumanActionRequired(RuntimeError):
    """Raised when a step needs a person and no reported outcome was supplied."""


@dataclass
class Step:
    kind: str
    description: str
    person: str
    requires_human: bool = True
    reversible: bool = False
    rollback_description: str = ""
    # What the human must report back for this step to count as done.
    expects: tuple[str, ...] = ()
    payload: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "description": self.description,
            "person": self.person,
            "requires_human": self.requires_human,
            "reversible": self.reversible,
            "rollback_description": self.rollback_description,
            "expects": list(self.expects),
            "payload": self.payload,
        }


@dataclass
class StepOutcome:
    step_id: str
    ok: bool
    detail: str
    external_ref: str | None = None
    amount_usd: Decimal | None = None
    reported_by: str | None = None

    def as_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "ok": self.ok,
            "detail": self.detail,
            "external_ref": self.external_ref,
            "amount_usd": str(self.amount_usd) if self.amount_usd is not None else None,
            "reported_by": self.reported_by,
        }


class ExecutionAdapter(abc.ABC):
    name = "unnamed"

    @abc.abstractmethod
    def plan(self, spec: StrategySpec, allocation: Allocation) -> list[Step]: ...

    @abc.abstractmethod
    def perform(self, step: Step, *, human_result: dict | None = None) -> StepOutcome: ...

    @abc.abstractmethod
    def rollback(self, step: Step, *, human_result: dict | None = None) -> StepOutcome: ...


class HumanPerformedAdapter(ExecutionAdapter):
    """Steps a person carries out and reports on."""

    name = "human"

    def plan(self, spec: StrategySpec, allocation: Allocation) -> list[Step]:
        if spec.resource_kind is ResourceKind.CAPITAL:
            return self._plan_capital(spec, allocation)
        return self._plan_labour(spec, allocation)

    def _plan_capital(self, spec: StrategySpec, allocation: Allocation) -> list[Step]:
        person = allocation.person
        provider = spec.raw.get("provider") or "the provider named in the offer"
        return [
            Step(
                kind="verify_offer_still_live",
                description=(
                    f"Re-open {spec.provenance.source_ref} and confirm the offer is still "
                    f"exactly as recorded: {spec.raw.get('return_basis', 'see offer')}. "
                    f"If the terms changed, abort — do not proceed on stale terms."
                ),
                person=person,
                reversible=True,
                rollback_description="nothing was done; no rollback needed",
                expects=("confirmed_terms_unchanged",),
                payload={"source_ref": spec.provenance.source_ref},
            ),
            Step(
                kind="transfer_capital",
                description=(
                    f"Move {allocation.capital_usd} USD of {person}'s deployable capital to "
                    f"{provider} to satisfy '{spec.title}'. Use {person}'s own account only."
                ),
                person=person,
                reversible=True,
                rollback_description=(
                    f"withdraw the {allocation.capital_usd} USD back to {person}'s bank "
                    f"account and report the reference"
                ),
                expects=("external_ref",),
                payload={"amount_usd": str(allocation.capital_usd)},
            ),
            Step(
                kind="hold_for_horizon",
                description=(
                    f"Hold for {spec.horizon_days} days as the offer requires, then check "
                    f"whether the payout actually landed."
                ),
                person=person,
                reversible=True,
                rollback_description="exit the position early and report what was returned",
                expects=("confirmed_held",),
                payload={"horizon_days": spec.horizon_days},
            ),
            Step(
                kind="record_realised_amount",
                description=(
                    f"Report the amount actually received (expected ~"
                    f"{allocation.expected_return_usd} USD, but report the real figure, "
                    f"including 0 or a negative number if that is what happened)."
                ),
                person=person,
                reversible=False,
                rollback_description="money already received cannot be un-received",
                expects=("amount_usd",),
                payload={"expected_usd": str(allocation.expected_return_usd)},
            ),
        ]

    def _plan_labour(self, spec: StrategySpec, allocation: Allocation) -> list[Step]:
        person = allocation.person
        platform = spec.raw.get("platform") or "the platform"
        return [
            Step(
                kind="verify_posting_still_open",
                description=(
                    f"Open {spec.provenance.source_ref} and confirm the posting is still "
                    f"open on the same terms."
                ),
                person=person,
                reversible=True,
                rollback_description="nothing was done",
                expects=("confirmed_terms_unchanged",),
            ),
            Step(
                kind="submit_proposal_manually",
                description=(
                    f"{person} writes and submits the proposal for '{spec.title}' on "
                    f"{platform} personally. Auto-submitted proposals breach platform "
                    f"policy — this step must not be automated (see docs/PLATFORM_TOS.md)."
                ),
                person=person,
                reversible=True,
                rollback_description="withdraw the proposal",
                expects=("external_ref",),
            ),
            Step(
                kind="deliver_work",
                description=(
                    f"Do the work: budget {allocation.hours} hours from {person}'s weekly "
                    f"allowance. Report actual hours spent."
                ),
                person=person,
                reversible=False,
                rollback_description="hours already spent cannot be recovered",
                expects=("hours_spent",),
                payload={"planned_hours": str(allocation.hours)},
            ),
            Step(
                kind="record_realised_amount",
                description=(
                    f"Report the amount actually paid out, net of platform fees "
                    f"(planned ~{allocation.expected_return_usd} USD). Report 0 if the "
                    f"client never paid."
                ),
                person=person,
                reversible=False,
                rollback_description="n/a",
                expects=("amount_usd",),
            ),
        ]

    def perform(self, step: Step, *, human_result: dict | None = None) -> StepOutcome:
        if human_result is None:
            raise HumanActionRequired(
                f"step {step.id} ({step.kind}) must be performed by {step.person} and the "
                f"outcome reported. Nothing was assumed."
            )
        missing = [k for k in step.expects if k not in human_result]
        if missing:
            raise HumanActionRequired(
                f"step {step.id} ({step.kind}) is incomplete: {step.person} must report "
                f"{missing}"
            )
        if human_result.get("failed"):
            return StepOutcome(
                step_id=step.id,
                ok=False,
                detail=str(human_result.get("detail", "reported as failed by the operator")),
                reported_by=human_result.get("reported_by"),
            )
        amount = human_result.get("amount_usd")
        return StepOutcome(
            step_id=step.id,
            ok=True,
            detail=str(human_result.get("detail", f"{step.kind} completed by {step.person}")),
            external_ref=human_result.get("external_ref"),
            amount_usd=Decimal(str(amount)) if amount is not None else None,
            reported_by=human_result.get("reported_by"),
        )

    def rollback(self, step: Step, *, human_result: dict | None = None) -> StepOutcome:
        if not step.reversible:
            return StepOutcome(
                step_id=step.id,
                ok=False,
                detail=(
                    f"step {step.kind} is not reversible: {step.rollback_description}. "
                    f"Flagged for human attention rather than silently ignored."
                ),
            )
        if human_result is None:
            raise HumanActionRequired(
                f"rollback of {step.id} ({step.kind}) needs {step.person} to do it and "
                f"confirm: {step.rollback_description}"
            )
        return StepOutcome(
            step_id=step.id,
            ok=True,
            detail=f"rolled back: {human_result.get('detail', step.rollback_description)}",
            external_ref=human_result.get("external_ref"),
            reported_by=human_result.get("reported_by"),
        )


class DryRunAdapter(ExecutionAdapter):
    """Plans the same steps and performs none of them."""

    name = "dry_run"

    def __init__(self, inner: ExecutionAdapter | None = None):
        self.inner = inner or HumanPerformedAdapter()

    def plan(self, spec: StrategySpec, allocation: Allocation) -> list[Step]:
        return self.inner.plan(spec, allocation)

    def perform(self, step: Step, *, human_result: dict | None = None) -> StepOutcome:
        return StepOutcome(
            step_id=step.id,
            ok=True,
            detail=f"DRY RUN — would have: {step.description}",
            amount_usd=None,
        )

    def rollback(self, step: Step, *, human_result: dict | None = None) -> StepOutcome:
        return StepOutcome(
            step_id=step.id, ok=True, detail=f"DRY RUN — would roll back: {step.kind}"
        )


class AdapterRegistry:
    """Chooses the adapter for a strategy. Dry-run wins whenever dry_run is set."""

    def __init__(self, overrides: dict[str, ExecutionAdapter] | None = None):
        self._by_scanner: dict[str, ExecutionAdapter] = {
            "capital_yield": HumanPerformedAdapter(),
            "time_labor": HumanPerformedAdapter(),
        }
        if overrides:
            self._by_scanner.update(overrides)

    def for_spec(self, spec: StrategySpec, *, dry_run: bool) -> ExecutionAdapter:
        base = self._by_scanner.get(spec.scanner)
        if base is None:
            raise KeyError(
                f"no execution adapter for scanner {spec.scanner!r}; refusing to guess "
                f"how to carry out '{spec.title}'"
            )
        return DryRunAdapter(base) if dry_run else base
