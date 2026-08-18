"""Phase 3 — constraint solver (OR-Tools MILP).

What it does: given legally-cleared StrategySpec objects and the current
resource pools, choose which to run and at what size, maximising

    sum_i  var_i * (expected_return_i * confidence_i - lambda * stddev_i)

Two invariants the model structure guarantees:

* **Capital and time never appear in the same constraint.** There is one capital
  budget constraint and one hours constraint *per person*, plus a total-hours
  cap. No exchange rate between dollars and hours exists anywhere in this file,
  so the solver cannot spend hours as if they were money or vice versa.
* **Nothing the legal gate has not cleared can enter the model.** Specs that are
  PROHIBITED, or that need human review and have not been approved, are refused
  at the boundary — the solver raises rather than silently dropping them, so an
  ungated call is a loud bug, not a quiet one.

Indivisible strategies (a bank bonus, a fixed-price gig) get binary variables;
divisible ones (staking) get a continuous fraction in [min_fraction, 1].
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ortools.linear_solver import pywraplp

from app.config import AppConfig
from app.models.enums import ExecutionStage, LegalStatus, ResourceKind, StrategyStatus
from app.models.strategy import Allocation, AllocationPlan, StrategySpec

# Below this, a "divisible" allocation is not worth executing at all.
MIN_MEANINGFUL_FRACTION = 0.05
MONEY_Q = Decimal("0.0001")
HOURS_Q = Decimal("0.01")


class SolverInputError(RuntimeError):
    """Raised when the caller hands the solver something it must not consider."""


@dataclass
class ResourcePools:
    """Current, measured resources. Capital comes from the ledger, not config."""

    deployable_capital_usd: Decimal
    hours_by_person: dict[str, Decimal]
    total_hours_cap: Decimal
    capital_by_person: dict[str, Decimal] | None = None
    notes: list[str] = field(default_factory=list)

    def hours_for(self, person: str) -> Decimal:
        return self.hours_by_person.get(person, Decimal("0"))


def pools_from_config(
    config: AppConfig, deployable_capital_usd: Decimal | None = None
) -> ResourcePools:
    """Pools for the *first* cycle, before any ledger history exists.

    ``deployable_capital_usd`` should be supplied from the capital ledger once
    the ledger has rows; the config's starting figure is only a bootstrap.
    """
    if deployable_capital_usd is None:
        gross = config.capital_pool.starting_usd
        reserve = (gross * config.capital_pool.reserved_for_taxes_pct).quantize(MONEY_Q)
        deployable = gross - reserve
    else:
        deployable = deployable_capital_usd
    total_cap = min(config.time_pool.weekly_hrs, config.agent.max_weekly_time_hrs)
    return ResourcePools(
        deployable_capital_usd=deployable,
        hours_by_person=dict(config.time_pool.per_person_hrs),
        total_hours_cap=total_cap,
        notes=[
            "capital figure is the config bootstrap"
            if deployable_capital_usd is None
            else "capital figure measured from the capital ledger"
        ],
    )


class ConstraintSolver:
    def __init__(self, config: AppConfig):
        self.config = config
        self.risk_lambda = float(config.agent.risk_aversion_lambda)

    # -- boundary checks ----------------------------------------------------
    def _assert_gated(self, specs: list[StrategySpec]) -> None:
        for spec in specs:
            if spec.legal.status is LegalStatus.PROHIBITED:
                raise SolverInputError(
                    f"{spec.strategy_key}: PROHIBITED strategies must never reach the "
                    f"solver — the legal gate is supposed to run first"
                )
            if spec.needs_human_legal_review and spec.status is not StrategyStatus.APPROVED:
                raise SolverInputError(
                    f"{spec.strategy_key}: legal_status={spec.legal.status.value} requires "
                    f"a recorded human approval before it can be planned "
                    f"(status={spec.status.value})"
                )
            if spec.status is StrategyStatus.REJECTED:
                raise SolverInputError(
                    f"{spec.strategy_key}: was rejected by a human and cannot be planned"
                )

    def _stage_caps(self, stage: ExecutionStage) -> tuple[Decimal | None, int | None]:
        """(total capital cap, max strategies) implied by the autonomy stage."""
        if stage is ExecutionStage.DRY_RUN:
            return None, None
        if stage is ExecutionStage.STAGED:
            # Smallest real amount, one strategy, human-approved. Mirrored as a
            # hard runtime check in app/execution/staging.py.
            return self.config.execution.staging.max_first_deployment_usd, 1
        return None, None

    # -- solve --------------------------------------------------------------
    def solve(
        self,
        specs: list[StrategySpec],
        pools: ResourcePools,
        stage: ExecutionStage = ExecutionStage.DRY_RUN,
    ) -> AllocationPlan:
        self._assert_gated(specs)

        eligible: list[StrategySpec] = []
        skipped: list[str] = []
        for spec in specs:
            if spec.is_expired():
                skipped.append(f"{spec.strategy_key}: expired")
                continue
            if spec.expected_return_usd <= 0:
                skipped.append(f"{spec.strategy_key}: non-positive expected return")
                continue
            if spec.resource_kind is ResourceKind.CAPITAL:
                if spec.capital_required_usd > pools.deployable_capital_usd and not spec.divisible:
                    skipped.append(
                        f"{spec.strategy_key}: needs {spec.capital_required_usd} USD, pool "
                        f"has {pools.deployable_capital_usd}"
                    )
                    continue
            else:
                if spec.time_required_hrs > pools.hours_for(spec.person):
                    skipped.append(
                        f"{spec.strategy_key}: needs {spec.time_required_hrs}h, "
                        f"{spec.person} has {pools.hours_for(spec.person)}h"
                    )
                    continue
            eligible.append(spec)

        if not eligible:
            return AllocationPlan(
                feasible=False,
                solver_status="NO_ELIGIBLE_STRATEGIES",
                reason="; ".join(skipped) or "no strategies supplied",
            )

        solver = pywraplp.Solver.CreateSolver("SCIP") or pywraplp.Solver.CreateSolver("CBC")
        if solver is None:  # pragma: no cover - depends on ortools build
            raise RuntimeError("no MILP backend available in this OR-Tools build")

        capital_cap, max_count = self._stage_caps(stage)
        capital_budget = pools.deployable_capital_usd
        if capital_cap is not None:
            capital_budget = min(capital_budget, capital_cap)
        max_position = self.config.execution.production.max_position_usd

        variables = []
        for idx, spec in enumerate(eligible):
            if spec.divisible:
                var = solver.NumVar(0.0, 1.0, f"x{idx}")
                # A tiny fraction is operationally pointless; force 0 or >= floor.
                gate = solver.BoolVar(f"g{idx}")
                solver.Add(var <= gate)
                solver.Add(var >= MIN_MEANINGFUL_FRACTION * gate)
            else:
                var = solver.BoolVar(f"y{idx}")
                gate = var
            variables.append((spec, var, gate))

        # --- capital constraint (dollars only) ---
        capital_terms = [
            float(spec.capital_required_usd) * var
            for spec, var, _ in variables
            if spec.resource_kind is ResourceKind.CAPITAL
        ]
        if capital_terms:
            solver.Add(solver.Sum(capital_terms) <= float(capital_budget))
        for spec, var, _ in variables:
            if spec.resource_kind is ResourceKind.CAPITAL and max_position > 0:
                solver.Add(float(spec.capital_required_usd) * var <= float(max_position))

        # --- per-person capital caps, when the ledger tracks them separately ---
        if pools.capital_by_person:
            for person, cap in pools.capital_by_person.items():
                terms = [
                    float(spec.capital_required_usd) * var
                    for spec, var, _ in variables
                    if spec.resource_kind is ResourceKind.CAPITAL and spec.person == person
                ]
                if terms:
                    solver.Add(solver.Sum(terms) <= float(cap))

        # --- hours constraints (hours only; never combined with dollars) ---
        for person in {spec.person for spec, _, _ in variables}:
            terms = [
                float(spec.time_required_hrs) * var
                for spec, var, _ in variables
                if spec.resource_kind is ResourceKind.TIME and spec.person == person
            ]
            if terms:
                solver.Add(solver.Sum(terms) <= float(pools.hours_for(person)))
        hour_terms = [
            float(spec.time_required_hrs) * var
            for spec, var, _ in variables
            if spec.resource_kind is ResourceKind.TIME
        ]
        if hour_terms:
            solver.Add(solver.Sum(hour_terms) <= float(pools.total_hours_cap))

        # --- stage cardinality cap ---
        if max_count is not None:
            solver.Add(solver.Sum([gate for _, _, gate in variables]) <= max_count)

        # --- objective ---
        solver.Maximize(
            solver.Sum(
                [
                    var
                    * (
                        float(spec.expected_return_usd) * spec.confidence
                        - self.risk_lambda * float(spec.return_stddev_usd)
                    )
                    for spec, var, _ in variables
                ]
            )
        )

        status = solver.Solve()
        status_name = {
            pywraplp.Solver.OPTIMAL: "OPTIMAL",
            pywraplp.Solver.FEASIBLE: "FEASIBLE",
            pywraplp.Solver.INFEASIBLE: "INFEASIBLE",
            pywraplp.Solver.UNBOUNDED: "UNBOUNDED",
            pywraplp.Solver.ABNORMAL: "ABNORMAL",
            pywraplp.Solver.NOT_SOLVED: "NOT_SOLVED",
        }.get(status, str(status))

        if status not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
            return AllocationPlan(
                feasible=False,
                solver_status=status_name,
                reason=(
                    f"solver returned {status_name} for {len(eligible)} eligible "
                    f"strategies against {capital_budget} USD / "
                    f"{pools.total_hours_cap}h"
                ),
            )

        allocations: list[Allocation] = []
        cap_by_person: dict[str, Decimal] = {}
        hrs_by_person: dict[str, Decimal] = {}
        total_capital = Decimal("0")
        total_hours = Decimal("0")
        total_return = Decimal("0")

        for spec, var, _ in variables:
            fraction = float(var.solution_value())
            if fraction < MIN_MEANINGFUL_FRACTION:
                continue
            frac_dec = Decimal(str(round(fraction, 6)))
            capital = (spec.capital_required_usd * frac_dec).quantize(MONEY_Q)
            hours = (spec.time_required_hrs * frac_dec).quantize(HOURS_Q)
            expected = (spec.expected_return_usd * frac_dec).quantize(MONEY_Q)
            allocations.append(
                Allocation(
                    strategy_key=spec.strategy_key,
                    person=spec.person,
                    resource_kind=spec.resource_kind,
                    capital_usd=capital,
                    hours=hours,
                    expected_return_usd=expected,
                    fraction=round(fraction, 6),
                )
            )
            total_capital += capital
            total_hours += hours
            total_return += expected
            if capital:
                cap_by_person[spec.person] = cap_by_person.get(spec.person, Decimal("0")) + capital
            if hours:
                hrs_by_person[spec.person] = hrs_by_person.get(spec.person, Decimal("0")) + hours

        if not allocations:
            return AllocationPlan(
                feasible=False,
                solver_status=status_name,
                reason=(
                    "solved, but every strategy scored worse than doing nothing once "
                    "risk aversion and confidence were applied"
                ),
            )

        return AllocationPlan(
            feasible=True,
            allocations=tuple(allocations),
            objective_value=Decimal(str(round(solver.Objective().Value(), 4))),
            total_capital_usd=total_capital,
            total_hours=total_hours,
            hours_by_person=hrs_by_person,
            capital_by_person=cap_by_person,
            expected_return_usd=total_return,
            solver_status=status_name,
            reason=(
                f"selected {len(allocations)} of {len(eligible)} eligible strategies"
                + (f"; skipped: {'; '.join(skipped)}" if skipped else "")
            ),
        )
