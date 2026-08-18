"""Phase 4 — execution engine guards, approval blocking and rollback."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.execution.adapters import AdapterRegistry
from app.execution.approval import ApprovalGate, ApprovalRejected, ApprovalTimeout
from app.execution.engine import ExecutionBlocked, ExecutionEngine
from app.execution.staging import (
    ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD,
    StageGuard,
    StagingViolation,
)
from app.killswitch.daemon import KillSwitchDaemon
from app.ledger import DEPLOYABLE, DEPLOYED, TAX_RESERVE, CapitalLedgerRepo
from app.legal.corpus import LegalCorpus
from app.legal.gate import LegalGate
from app.models.db_models import Execution, TaxEvent
from app.models.enums import (
    ExecutionStage,
    ExecutionStatus,
    KillSwitchTrigger,
    LegalStatus,
    ResourceKind,
    StrategyStatus,
)
from app.models.strategy import Allocation, AllocationPlan
from app.solver.allocator import ConstraintSolver, ResourcePools
from tests.conftest import REPO_ROOT, make_spec

RULES = REPO_ROOT / "config" / "legal_rules.yaml"


# --------------------------------------------------------------- utilities --
def seed(session, amount="7", reserve="3", person="person_a"):
    ledger = CapitalLedgerRepo(session)
    ledger.credit(person=person, amount_usd=Decimal(amount), reason="test seed")
    ledger.credit(
        person=person, amount_usd=Decimal(reserve), reason="test seed", bucket=TAX_RESERVE
    )
    session.commit()
    return ledger


def grant_dry_run_history(session, count=1):
    """Unlock the STAGED stage the way real usage does: a completed dry run."""
    from app.models.db_models import Strategy

    strategy = Strategy(
        strategy_key="history",
        title="history",
        scanner="capital_yield",
        source_type="MANUAL_ENTRY",
        source_ref="test",
        observed_at=datetime.now(timezone.utc),
        observed_by="person_a",
        resource_kind="CAPITAL",
        capital_required_usd=Decimal("1"),
        expected_return_usd=Decimal("1"),
        horizon_days=1,
        confidence=Decimal("0.9"),
        person="person_a",
        jurisdiction="IN",
        legal_status="CLEAR",
        status="APPROVED",
    )
    session.add(strategy)
    session.flush()
    for _ in range(count):
        session.add(
            Execution(
                strategy_id=strategy.id,
                person="person_a",
                stage=ExecutionStage.DRY_RUN.value,
                status=ExecutionStatus.SUCCEEDED.value,
                dry_run=True,
            )
        )
    session.commit()


def approve_legal(session, strategy_key, person="person_a"):
    gate = ApprovalGate(session)
    approval = gate.request(
        subject_kind="strategy_legal",
        subject_id=strategy_key,
        person=person,
        summary="test",
        expires_in_s=None,
    )
    gate.decide(approval.id, approve=True, decided_by="tester")


class AutoDecider:
    """Decides the newest pending approval on the Nth poll.

    Injected as ApprovalGate's ``sleep``, so it proves the gate really is
    polling-and-blocking rather than returning immediately.
    """

    def __init__(self, session, *, approve=True, decide_after=2, result=None):
        self.session = session
        self.approve = approve
        self.decide_after = decide_after
        self.result = result
        self.polls = 0
        self.decided: list[str] = []

    def __call__(self, _seconds: float) -> None:
        self.polls += 1
        if self.polls < self.decide_after:
            return
        gate = ApprovalGate(self.session)
        pending = gate.pending()
        if not pending:
            return
        gate.decide(
            pending[0].id,
            approve=self.approve,
            decided_by="tester",
            note="decided by AutoDecider",
            result=self.result,
        )
        self.decided.append(pending[0].id)


def plan_for(spec, *, capital="5", hours="0", expected="1.5"):
    return AllocationPlan(
        feasible=True,
        allocations=(
            Allocation(
                strategy_key=spec.strategy_key,
                person=spec.person,
                resource_kind=spec.resource_kind,
                capital_usd=Decimal(capital),
                hours=Decimal(hours),
                expected_return_usd=Decimal(expected),
            ),
        ),
        total_capital_usd=Decimal(capital),
        total_hours=Decimal(hours),
        expected_return_usd=Decimal(expected),
        solver_status="OPTIMAL",
    )


@pytest.fixture()
def clear_gate(config, session, tmp_path):
    """A gate that really does clear these strategies: reviewed rule + ingested citation.

    Without this the shipped (empty) ruleset resolves everything to UNREVIEWED,
    which is the correct default and is asserted separately below.
    """
    corpus = LegalCorpus(session)
    corpus.ingest_text(
        jurisdiction="IN",
        citation="Test Act s.1",
        source_url="https://example.gov/act",
        body="the operative text a human read for these tests",
        supplied_by="tester",
    )
    session.commit()
    rules = tmp_path / "cleared_rules.yaml"
    rules.write_text(
        """
version: 1
rules:
  - id: capital_ok
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CLEAR
    citations: ["Test Act s.1"]
    notes: cleared for tests
    reviewed_by: "Test Lawyer"
    reviewed_at: "2026-01-01T00:00:00+05:30"
  - id: labour_ok
    jurisdiction: IN
    match: {scanner: time_labor}
    status: CLEAR
    citations: ["Test Act s.1"]
    notes: cleared for tests
    reviewed_by: "Test Lawyer"
    reviewed_at: "2026-01-01T00:00:00+05:30"
""",
        encoding="utf-8",
    )
    return LegalGate(config, corpus, ruleset_path=rules)


def engine_for(config, session, **kwargs):
    """Engine with the strict, shipped ruleset unless a gate is passed in."""
    kwargs.setdefault("legal_gate", LegalGate(config, ruleset_path=RULES))
    return ExecutionEngine(config, session, **kwargs)


# ------------------------------------------------------------- dry run default
def test_dry_run_is_the_default_and_moves_nothing(config, session, clear_gate):
    ledger = seed(session)
    spec = make_spec()
    engine = engine_for(config, session, legal_gate=clear_gate)
    report = engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})

    assert report.dry_run is True
    assert report.results[0].status == ExecutionStatus.SUCCEEDED.value
    assert ledger.deployable() == Decimal("7.0000")
    assert ledger.deployed() == Decimal("0.0000")
    assert "nothing was moved" in report.results[0].detail


def test_dry_run_needs_no_approval(config, session, clear_gate):
    seed(session)
    spec = make_spec()
    engine = engine_for(config, session, legal_gate=clear_gate)
    engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})
    assert ApprovalGate(session).pending() == []


def test_live_with_dry_run_stage_is_refused(config, session):
    seed(session)
    spec = make_spec(status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    with pytest.raises(ExecutionBlocked, match="stage=DRY_RUN"):
        engine.execute_plan(
            plan_for(spec), {spec.strategy_key: spec}, live=True, stage=ExecutionStage.DRY_RUN
        )


def test_live_refused_when_identity_secrets_are_missing(session, monkeypatch, tmp_path):
    monkeypatch.delenv("PAN_A", raising=False)
    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(tmp_path / "m.yaml"))
    from app.config import load_config

    config = load_config(REPO_ROOT / "config" / "agent.yaml")
    seed(session)
    grant_dry_run_history(session)
    spec = make_spec(status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    with pytest.raises(Exception, match="PAN_A"):
        engine.execute_plan(
            plan_for(spec, capital="2"),
            {spec.strategy_key: spec},
            live=True,
            stage=ExecutionStage.STAGED,
        )


# ------------------------------------------------------------- staging caps --
def test_config_cannot_raise_the_first_deployment_ceiling(config, session):
    loose = config.model_copy(
        update={
            "execution": config.execution.model_copy(
                update={
                    "staging": config.execution.staging.model_copy(
                        update={"max_first_deployment_usd": Decimal("500")}
                    )
                }
            )
        }
    )
    guard = StageGuard(loose, session)
    assert guard.first_deployment_cap() == ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD == Decimal("3")


def test_first_live_deployment_over_the_cap_is_refused(config, session):
    guard = StageGuard(config, session)
    with pytest.raises(StagingViolation, match="hard cap is 3"):
        guard.assert_capital_allowed(
            ExecutionStage.STAGED, total_capital_usd=Decimal("5"), strategy_count=1
        )


def test_staged_stage_allows_only_one_strategy(config, session):
    guard = StageGuard(config, session)
    with pytest.raises(StagingViolation, match="exactly one strategy"):
        guard.assert_capital_allowed(
            ExecutionStage.STAGED, total_capital_usd=Decimal("2"), strategy_count=2
        )


def test_stages_cannot_be_skipped(config, session):
    guard = StageGuard(config, session)
    assert guard.highest_permitted_stage() is ExecutionStage.DRY_RUN
    with pytest.raises(StagingViolation, match="not unlocked"):
        guard.assert_stage_allowed(ExecutionStage.BOUNDED)
    grant_dry_run_history(session)
    assert guard.highest_permitted_stage() is ExecutionStage.STAGED
    guard.assert_stage_allowed(ExecutionStage.STAGED)
    with pytest.raises(StagingViolation, match="not unlocked"):
        guard.assert_stage_allowed(ExecutionStage.BOUNDED)


def test_full_autonomy_needs_the_env_unlock_even_with_a_record(config, session, monkeypatch):
    from app.models.db_models import Strategy

    grant_dry_run_history(session)
    strategy = session.query(Strategy).first()
    for stage, count in ((ExecutionStage.STAGED, 3), (ExecutionStage.BOUNDED, 10)):
        for _ in range(count):
            session.add(
                Execution(
                    strategy_id=strategy.id,
                    person="person_a",
                    stage=stage.value,
                    status=ExecutionStatus.SUCCEEDED.value,
                    dry_run=False,
                )
            )
    session.commit()
    guard = StageGuard(config, session)
    monkeypatch.delenv("AGENT_ALLOW_FULL_AUTONOMY", raising=False)
    assert guard.highest_permitted_stage() is ExecutionStage.BOUNDED
    monkeypatch.setenv("AGENT_ALLOW_FULL_AUTONOMY", "1")
    assert guard.highest_permitted_stage() is ExecutionStage.FULL


# ----------------------------------------------------------- legal recheck --
def test_legal_gate_is_rechecked_at_execution_time(config, session):
    seed(session)
    # Approved by a human at scan time, but the gate now says UNREVIEWED and no
    # approval row exists, so execution must refuse.
    spec = make_spec(legal_status=LegalStatus.UNREVIEWED, status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    report = engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})
    assert report.results[0].status == ExecutionStatus.BLOCKED.value
    assert "requires human review" in report.results[0].detail


def test_recorded_legal_approval_unblocks_execution(config, session):
    seed(session)
    spec = make_spec(legal_status=LegalStatus.UNREVIEWED, status=StrategyStatus.APPROVED)
    approve_legal(session, spec.strategy_key)
    engine = engine_for(config, session)
    report = engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})
    assert report.results[0].status == ExecutionStatus.SUCCEEDED.value


def test_prohibited_jurisdiction_is_hard_blocked_at_execution(config, session):
    seed(session)
    spec = make_spec(jurisdiction="DE", status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    report = engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})
    assert report.results[0].status == ExecutionStatus.BLOCKED.value
    assert "PROHIBITED" in report.results[0].detail


# --------------------------------------------------------- approval blocking --
def test_live_execution_blocks_until_a_human_approves(config, session, clear_gate):
    seed(session)
    grant_dry_run_history(session)
    spec = make_spec()
    decider = AutoDecider(session, approve=True, decide_after=3, result={"amount_usd": "3.4"})
    gate = ApprovalGate(session, sleep=decider)
    engine = engine_for(
        config,
        session,
        legal_gate=clear_gate,
        approval_gate=gate,
        step_reporter=lambda step, execution_id: {
            "amount_usd": "3.4",
            "external_ref": "TXN-1",
            "confirmed_terms_unchanged": True,
            "confirmed_held": True,
            "hours_spent": "0",
            "reported_by": "tester",
        },
    )
    report = engine.execute_plan(
        plan_for(spec, capital="3", expected="0.4"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    assert decider.polls >= 3, "the gate returned without actually waiting"
    assert report.results[0].status == ExecutionStatus.SUCCEEDED.value
    assert report.dry_run is False


def test_rejected_approval_stops_execution_and_moves_no_money(config, session, clear_gate):
    ledger = seed(session)
    grant_dry_run_history(session)
    spec = make_spec()
    decider = AutoDecider(session, approve=False, decide_after=2)
    gate = ApprovalGate(session, sleep=decider)
    engine = engine_for(config, session, legal_gate=clear_gate, approval_gate=gate)
    report = engine.execute_plan(
        plan_for(spec, capital="3"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    assert report.results[0].status == ExecutionStatus.REJECTED.value
    assert ledger.deployable() == Decimal("7.0000")
    assert ledger.deployed() == Decimal("0.0000")


def test_approval_timeout_is_treated_as_refusal(config, session):
    gate = ApprovalGate(session, sleep=lambda _s: None)
    approval = gate.request(
        subject_kind="execution",
        subject_id="x",
        person="person_a",
        summary="s",
        expires_in_s=0,
    )
    with pytest.raises(ApprovalTimeout, match="silence as refusal"):
        gate.wait_for(approval.id)


def test_a_decision_cannot_be_changed(config, session):
    gate = ApprovalGate(session)
    approval = gate.request(
        subject_kind="execution", subject_id="x", person="person_a", summary="s"
    )
    gate.decide(approval.id, approve=True, decided_by="tester")
    with pytest.raises(ValueError, match="decisions are final"):
        gate.decide(approval.id, approve=False, decided_by="tester")
    with pytest.raises(ApprovalRejected):
        rejected = gate.request(
            subject_kind="execution", subject_id="y", person="person_a", summary="s"
        )
        gate.decide(rejected.id, approve=False, decided_by="tester", note="no")
        gate.wait_for(rejected.id)


def test_approval_requires_a_named_decider(config, session):
    gate = ApprovalGate(session)
    approval = gate.request(
        subject_kind="execution", subject_id="x", person="person_a", summary="s"
    )
    with pytest.raises(ValueError, match="must name the human"):
        gate.decide(approval.id, approve=True, decided_by="  ")


# --------------------------------------------------------------- settlement --
def test_successful_live_run_records_income_reserve_and_tax_event(
    config, session, clear_gate
):
    ledger = seed(session)
    grant_dry_run_history(session)
    spec = make_spec(raw={"kind": "BANK_BONUS"})
    decider = AutoDecider(session, approve=True, decide_after=2)
    gate = ApprovalGate(session, sleep=decider)
    engine = engine_for(
        config,
        session,
        legal_gate=clear_gate,
        approval_gate=gate,
        step_reporter=lambda step, execution_id: {
            "amount_usd": "4.0",  # 3 principal + 1 gain
            "external_ref": "TXN-9",
            "confirmed_terms_unchanged": True,
            "confirmed_held": True,
            "reported_by": "tester",
        },
    )
    engine.execute_plan(
        plan_for(spec, capital="3", expected="1"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    # 7 - 3 deployed, then 3 principal back + 0.70 net gain (30% reserved)
    assert ledger.deployed() == Decimal("0.0000")
    assert ledger.deployable() == Decimal("7.7000")
    assert ledger.tax_reserve() == Decimal("3.3000")
    event = session.query(TaxEvent).one()
    assert event.person == "person_a"
    assert event.gross_amount_usd == Decimal("1.0000")
    assert event.is_estimate is True
    assert "FIRST-PASS ESTIMATE" in event.rate_basis


def test_a_reported_loss_is_debited(config, session, clear_gate):
    ledger = seed(session)
    grant_dry_run_history(session)
    spec = make_spec()
    gate = ApprovalGate(session, sleep=AutoDecider(session, decide_after=2))
    engine = engine_for(
        config,
        session,
        legal_gate=clear_gate,
        approval_gate=gate,
        step_reporter=lambda step, execution_id: {
            "amount_usd": "2.0",  # deployed 3, got 2 back
            "external_ref": "TXN-L",
            "confirmed_terms_unchanged": True,
            "confirmed_held": True,
            "reported_by": "tester",
        },
    )
    engine.execute_plan(
        plan_for(spec, capital="3", expected="1"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    assert ledger.deployable() == Decimal("6.0000")
    assert session.query(TaxEvent).count() == 0
    execution = session.query(Execution).filter(Execution.dry_run.is_(False)).one()
    assert execution.realised_pnl_usd == Decimal("-1.0000")


# ----------------------------------------------------------------- rollback --
def test_a_failed_step_rolls_back_and_returns_the_capital(config, session, clear_gate):
    ledger = seed(session)
    grant_dry_run_history(session)
    spec = make_spec()
    gate = ApprovalGate(session, sleep=AutoDecider(session, decide_after=2))

    calls = {"n": 0}

    def reporter(step, execution_id):
        calls["n"] += 1
        if step.kind == "transfer_capital":
            return {"failed": True, "detail": "bank rejected the transfer", "external_ref": "x"}
        return {
            "confirmed_terms_unchanged": True,
            "confirmed_held": True,
            "external_ref": "x",
            "amount_usd": "0",
            "reported_by": "tester",
        }

    engine = engine_for(
        config, session, legal_gate=clear_gate, approval_gate=gate, step_reporter=reporter
    )
    report = engine.execute_plan(
        plan_for(spec, capital="3"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    result = report.results[0]
    assert result.status == ExecutionStatus.ROLLED_BACK.value
    assert "bank rejected" in result.detail
    assert result.rollback, "a rollback log must be recorded"
    assert ledger.deployed() == Decimal("0.0000")
    assert ledger.deployable() == Decimal("7.0000")


def test_irreversible_step_is_flagged_not_silently_skipped(config, session):
    from app.execution.adapters import HumanPerformedAdapter, Step

    adapter = HumanPerformedAdapter()
    step = Step(
        kind="record_realised_amount",
        description="d",
        person="person_a",
        reversible=False,
        rollback_description="money already received cannot be un-received",
    )
    outcome = adapter.rollback(step)
    assert outcome.ok is False
    assert "not reversible" in outcome.detail


def test_human_step_without_a_report_raises_rather_than_assuming(config):
    from app.execution.adapters import HumanActionRequired, HumanPerformedAdapter, Step

    adapter = HumanPerformedAdapter()
    step = Step(kind="transfer_capital", description="d", person="person_a", expects=("external_ref",))
    with pytest.raises(HumanActionRequired, match="Nothing was assumed"):
        adapter.perform(step)
    with pytest.raises(HumanActionRequired, match="must report"):
        adapter.perform(step, human_result={})


# --------------------------------------------------------------- kill switch --
def test_a_fired_kill_switch_blocks_all_execution(config, session):
    seed(session)
    KillSwitchDaemon(config, session, actions=[]).fire(KillSwitchTrigger.MANUAL)
    spec = make_spec(status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    with pytest.raises(ExecutionBlocked, match="kill switch has fired"):
        engine.execute_plan(plan_for(spec), {spec.strategy_key: spec})


def test_capital_floor_breach_blocks_live_execution(config, session):
    ledger = CapitalLedgerRepo(session)
    ledger.credit(person="person_a", amount_usd=Decimal("4"), reason="tiny")
    session.commit()
    grant_dry_run_history(session)
    spec = make_spec(status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    with pytest.raises(ExecutionBlocked, match="capital floor"):
        engine.execute_plan(
            plan_for(spec, capital="2"),
            {spec.strategy_key: spec},
            live=True,
            stage=ExecutionStage.STAGED,
        )


def test_daily_loss_cap_blocks_live_execution(config, session):
    from app.models.db_models import Strategy

    seed(session, amount="50", reserve="5")
    grant_dry_run_history(session)
    strategy = session.query(Strategy).first()
    session.add(
        Execution(
            strategy_id=strategy.id,
            person="person_a",
            stage=ExecutionStage.STAGED.value,
            status=ExecutionStatus.SUCCEEDED.value,
            dry_run=False,
            realised_pnl_usd=Decimal("-12"),
            finished_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    spec = make_spec(status=StrategyStatus.APPROVED)
    engine = engine_for(config, session)
    with pytest.raises(ExecutionBlocked, match="daily loss cap"):
        engine.execute_plan(
            plan_for(spec, capital="2"),
            {spec.strategy_key: spec},
            live=True,
            stage=ExecutionStage.STAGED,
        )


def test_ledger_refuses_to_overdraw(config, session):
    ledger = seed(session, amount="2", reserve="0")
    with pytest.raises(ValueError, match="only 2.0000 available"):
        ledger.debit(person="person_a", amount_usd=Decimal("5"), reason="too much")


def test_time_ledger_refuses_to_overcommit(config, session):
    from app.ledger import TimeLedgerRepo

    repo = TimeLedgerRepo(session, dict(config.time_pool.per_person_hrs))
    repo.commit_hours(person="person_a", hours=Decimal("9"), reason="work")
    session.commit()
    assert repo.available("person_a") == Decimal("1")
    with pytest.raises(ValueError, match="refusing to commit"):
        repo.commit_hours(person="person_a", hours=Decimal("5"), reason="more work")


def test_time_strategy_consumes_hours_not_capital(config, session, clear_gate):
    ledger = seed(session)
    grant_dry_run_history(session)
    spec = make_spec(
        key="gig:a",
        scanner="time_labor",
        kind=ResourceKind.TIME,
        capital="0",
        hours="4",
        expected="40",
    )
    gate = ApprovalGate(session, sleep=AutoDecider(session, decide_after=2))
    engine = engine_for(
        config,
        session,
        legal_gate=clear_gate,
        approval_gate=gate,
        step_reporter=lambda step, execution_id: {
            "confirmed_terms_unchanged": True,
            "external_ref": "PROP-1",
            "hours_spent": "4",
            "amount_usd": "40",
            "reported_by": "tester",
        },
    )
    engine.execute_plan(
        plan_for(spec, capital="0", hours="4", expected="40"),
        {spec.strategy_key: spec},
        live=True,
        stage=ExecutionStage.STAGED,
    )
    from app.ledger import TimeLedgerRepo

    assert TimeLedgerRepo(session, dict(config.time_pool.per_person_hrs)).available(
        "person_a"
    ) == Decimal("6")
    assert ledger.deployed() == Decimal("0.0000")
    # Gig income is real income: 40 gross -> 28 deployable + 12 reserve, on top of seed
    assert ledger.deployable() == Decimal("35.0000")
    assert ledger.tax_reserve() == Decimal("15.0000")


def test_adapter_registry_refuses_unknown_scanners(config):
    spec = make_spec(scanner="mystery")
    with pytest.raises(KeyError, match="refusing to guess"):
        AdapterRegistry().for_spec(spec, dry_run=True)


def test_solver_and_engine_agree_on_the_staged_cap(config, session):
    """End-to-end: the solver's plan is inside the cap the engine enforces."""
    seed(session)
    grant_dry_run_history(session)
    specs = [make_spec(key="cap:a", capital="5", expected="2", status=StrategyStatus.APPROVED)]
    pools = ResourcePools(
        deployable_capital_usd=Decimal("7"),
        hours_by_person={"person_a": Decimal("10")},
        total_hours_cap=Decimal("20"),
    )
    plan = ConstraintSolver(config).solve(specs, pools, stage=ExecutionStage.STAGED)
    # 5 > 3, and the strategy is indivisible, so no feasible staged plan exists.
    assert not plan.feasible
    guard = StageGuard(config, session)
    guard.assert_capital_allowed(
        ExecutionStage.STAGED, total_capital_usd=Decimal("3"), strategy_count=1
    )
