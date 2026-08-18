"""Phase 3 — solver, validated against synthetic fixtures only."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.models.enums import ExecutionStage, LegalStatus, ResourceKind, StrategyStatus
from app.models.strategy import StrategySpec
from app.solver.allocator import (
    ConstraintSolver,
    ResourcePools,
    SolverInputError,
    pools_from_config,
)
from tests.conftest import make_spec


@pytest.fixture()
def pools():
    return ResourcePools(
        deployable_capital_usd=Decimal("7"),
        hours_by_person={"person_a": Decimal("10"), "person_b": Decimal("10")},
        total_hours_cap=Decimal("20"),
    )


# ------------------------------------------------------------- happy paths --
def test_capital_only_plan(config, pools):
    specs = [make_spec(key="cap:a", capital="5", expected="1.5")]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible
    assert plan.total_capital_usd == Decimal("5.0000")
    assert plan.total_hours == Decimal("0.00")
    assert plan.allocations[0].resource_kind is ResourceKind.CAPITAL


def test_time_only_plan(config, pools):
    specs = [
        make_spec(
            key="gig:a",
            scanner="time_labor",
            kind=ResourceKind.TIME,
            capital="0",
            hours="6",
            expected="60",
        )
    ]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible
    assert plan.total_hours == Decimal("6.00")
    assert plan.total_capital_usd == Decimal("0.0000")


def test_capital_and_time_are_budgeted_independently(config, pools):
    """A plan may exhaust both pools; neither substitutes for the other."""
    specs = [
        make_spec(key="cap:a", capital="7", expected="2"),
        make_spec(
            key="gig:a",
            scanner="time_labor",
            kind=ResourceKind.TIME,
            capital="0",
            hours="10",
            expected="100",
            person="person_b",
        ),
    ]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible
    assert plan.total_capital_usd == Decimal("7.0000")
    assert plan.total_hours == Decimal("10.00")
    assert plan.capital_by_person == {"person_a": Decimal("7.0000")}
    assert plan.hours_by_person == {"person_b": Decimal("10.00")}


def test_hours_cannot_be_spent_as_capital(config):
    """20 free hours do not let a $7-capital strategy run when cash is $1."""
    pools = ResourcePools(
        deployable_capital_usd=Decimal("1"),
        hours_by_person={"person_a": Decimal("10"), "person_b": Decimal("10")},
        total_hours_cap=Decimal("20"),
    )
    specs = [make_spec(key="cap:a", capital="7", expected="5")]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert not plan.feasible
    assert "needs 7 USD, pool has 1" in plan.reason


def test_divisible_strategy_is_partially_funded(config, pools):
    specs = [make_spec(key="stake:a", capital="20", expected="4", divisible=True)]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible
    assert plan.total_capital_usd <= Decimal("7")
    assert plan.allocations[0].fraction < 1.0


def test_indivisible_strategy_is_all_or_nothing(config, pools):
    specs = [make_spec(key="bonus:a", capital="20", expected="4", divisible=False)]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert not plan.feasible


# ----------------------------------------------------------- infeasibility --
def test_no_strategies_is_infeasible_not_empty_success(config, pools):
    plan = ConstraintSolver(config).solve([], pools)
    assert not plan.feasible
    assert plan.solver_status == "NO_ELIGIBLE_STRATEGIES"


def test_hours_beyond_a_persons_allowance_are_refused(config, pools):
    specs = [
        make_spec(
            key="gig:big",
            scanner="time_labor",
            kind=ResourceKind.TIME,
            capital="0",
            hours="15",
            expected="200",
        )
    ]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert not plan.feasible
    assert "person_a has 10h" in plan.reason


def test_total_hours_cap_binds_across_people(config):
    pools = ResourcePools(
        deployable_capital_usd=Decimal("0"),
        hours_by_person={"person_a": Decimal("10"), "person_b": Decimal("10")},
        total_hours_cap=Decimal("12"),
    )
    specs = [
        make_spec(
            key=f"gig:{p}",
            scanner="time_labor",
            kind=ResourceKind.TIME,
            capital="0",
            hours="10",
            expected="100",
            person=p,
        )
        for p in ("person_a", "person_b")
    ]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible
    assert plan.total_hours <= Decimal("12.00")
    assert len(plan.allocations) == 1


def test_negative_expected_return_is_skipped(config, pools):
    specs = [make_spec(key="bad:a", capital="5", expected="-1")]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert not plan.feasible
    assert "non-positive expected return" in plan.reason


def test_risk_aversion_can_reject_a_volatile_strategy(config, pools):
    hostile = config.model_copy(
        update={"agent": config.agent.model_copy(update={"risk_aversion_lambda": 50.0})}
    )
    specs = [make_spec(key="vol:a", capital="5", expected="1", stddev="10", divisible=False)]
    plan = ConstraintSolver(hostile).solve(specs, pools)
    assert not plan.feasible
    assert "worse than doing nothing" in plan.reason


# ------------------------------------------------------------ legal gating --
def test_prohibited_strategy_never_reaches_the_model(config, pools):
    specs = [make_spec(legal_status=LegalStatus.PROHIBITED)]
    with pytest.raises(SolverInputError, match="PROHIBITED"):
        ConstraintSolver(config).solve(specs, pools)


@pytest.mark.parametrize(
    "status", [LegalStatus.AMBIGUOUS, LegalStatus.CONDITIONAL, LegalStatus.UNREVIEWED]
)
def test_unapproved_review_status_is_refused(config, pools, status):
    specs = [make_spec(legal_status=status)]
    with pytest.raises(SolverInputError, match="requires a recorded human approval"):
        ConstraintSolver(config).solve(specs, pools)


@pytest.mark.parametrize(
    "status", [LegalStatus.AMBIGUOUS, LegalStatus.CONDITIONAL, LegalStatus.UNREVIEWED]
)
def test_human_approved_review_status_is_allowed(config, pools, status):
    specs = [make_spec(legal_status=status, status=StrategyStatus.APPROVED)]
    plan = ConstraintSolver(config).solve(specs, pools)
    assert plan.feasible


def test_human_rejected_strategy_is_refused(config, pools):
    specs = [make_spec(status=StrategyStatus.REJECTED)]
    with pytest.raises(SolverInputError, match="rejected by a human"):
        ConstraintSolver(config).solve(specs, pools)


# ------------------------------------------------------------ stage limits --
def test_staged_stage_caps_capital_and_cardinality(config, pools):
    specs = [
        make_spec(key="cap:a", capital="5", expected="2"),
        make_spec(key="cap:b", capital="2", expected="1"),
    ]
    plan = ConstraintSolver(config).solve(specs, pools, stage=ExecutionStage.STAGED)
    assert plan.feasible
    assert plan.total_capital_usd <= Decimal("3")
    assert len(plan.allocations) == 1


def test_position_cap_is_applied(config, pools):
    rich = ResourcePools(
        deployable_capital_usd=Decimal("5000"),
        hours_by_person={"person_a": Decimal("10")},
        total_hours_cap=Decimal("20"),
    )
    specs = [make_spec(key="cap:big", capital="500", expected="50")]
    plan = ConstraintSolver(config).solve(specs, rich, stage=ExecutionStage.BOUNDED)
    assert not plan.feasible  # 500 > max_position_usd 100


def test_per_person_capital_caps_are_respected(config):
    pools = ResourcePools(
        deployable_capital_usd=Decimal("100"),
        hours_by_person={"person_a": Decimal("10"), "person_b": Decimal("10")},
        total_hours_cap=Decimal("20"),
        capital_by_person={"person_a": Decimal("2"), "person_b": Decimal("50")},
    )
    specs = [
        make_spec(key="cap:a", capital="10", expected="5", person="person_a"),
        make_spec(key="cap:b", capital="10", expected="4", person="person_b"),
    ]
    plan = ConstraintSolver(config).solve(specs, pools, stage=ExecutionStage.BOUNDED)
    assert plan.feasible
    assert {a.person for a in plan.allocations} == {"person_b"}


# ------------------------------------------------------------------- pools --
def test_pools_from_config_reserves_taxes(config):
    pools = pools_from_config(config)
    assert pools.deployable_capital_usd == Decimal("7.0000")  # 10 - 30%
    assert pools.total_hours_cap == Decimal("20")
    assert "bootstrap" in pools.notes[0]


def test_pools_from_ledger_figure_is_labelled(config):
    pools = pools_from_config(config, Decimal("4.25"))
    assert pools.deployable_capital_usd == Decimal("4.25")
    assert "capital ledger" in pools.notes[0]


# ------------------------------------------------------- spec-level guards --
def test_time_strategy_cannot_declare_capital():
    with pytest.raises(ValueError, match="not fungible"):
        make_spec(kind=ResourceKind.TIME, capital="5", hours="2")


def test_capital_strategy_needs_capital():
    with pytest.raises(ValueError, match="needs capital_required_usd"):
        make_spec(kind=ResourceKind.CAPITAL, capital="0")


def test_spec_fingerprint_changes_with_the_numbers():
    a = make_spec(expected="1")
    b = make_spec(expected="2")
    assert a.fingerprint() != b.fingerprint()
    assert isinstance(a, StrategySpec)
