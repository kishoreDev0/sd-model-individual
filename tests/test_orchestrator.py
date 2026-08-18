"""Phase 6 — the weekly loop and its human checkpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import yaml

from app.execution.approval import ApprovalGate
from app.killswitch.daemon import KillSwitchDaemon
from app.killswitch.state import is_halted
from app.ledger import CapitalLedgerRepo
from app.legal.corpus import LegalCorpus
from app.legal.gate import LegalGate
from app.models.db_models import CycleRun, Execution
from app.models.enums import ExecutionStage, KillSwitchTrigger
from app.orchestrator import Orchestrator, bootstrap_capital
from tests.conftest import REPO_ROOT

RULES = REPO_ROOT / "config" / "legal_rules.yaml"
OBSERVED = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()


def real_offer(**over):
    base = {
        "id": "bonus1",
        "title": "Bank X signup bonus",
        "kind": "BANK_BONUS",
        "provider": "Bank X",
        "jurisdiction": "IN",
        "person": "person_a",
        "capital_required_usd": 3,
        "payout_usd": 1.0,
        "horizon_days": 30,
        "confidence": 0.9,
        "observed_at": OBSERVED,
        "observed_by": "person_a",
        "source_url": "https://bankx.test/offer",
    }
    base.update(over)
    return base


def write_offers(path, records):
    path.write_text(
        yaml.safe_dump({"version": 1, "capital_yield_offers": records}, sort_keys=False),
        encoding="utf-8",
    )


def orch_for(config, session, **kwargs):
    kwargs.setdefault("legal_gate", LegalGate(config, LegalCorpus(session), ruleset_path=RULES))
    return Orchestrator(config, session, **kwargs)


# ---------------------------------------------------------------- bootstrap --
def test_bootstrap_seeds_the_ledger_once(config, session):
    result = bootstrap_capital(config, session, funded_by="the two of us")
    assert result["total_holdings_usd"] == "10.0000"
    assert result["deployable_usd"] == "7.0000"
    assert result["tax_reserve_usd"] == "3.0000"
    with pytest.raises(ValueError, match="refusing to seed twice"):
        bootstrap_capital(config, session, funded_by="again")


def test_bootstrap_attributes_capital_per_person(config, session):
    bootstrap_capital(config, session, funded_by="us")
    balances = CapitalLedgerRepo(session).balances_by_person()
    assert set(balances) == {"person_a", "person_b"}
    assert balances["person_a"] == Decimal("3.5000")


def test_seed_capital_creates_no_tax_event(config, session):
    from app.models.db_models import TaxEvent

    bootstrap_capital(config, session, funded_by="us")
    assert session.query(TaxEvent).count() == 0


# -------------------------------------------------------------- empty cycle --
def test_cycle_with_no_offers_is_infeasible_and_executes_nothing(config, session):
    bootstrap_capital(config, session, funded_by="us")
    report = orch_for(config, session).run_cycle()
    assert report.plan["feasible"] is False
    assert report.execution is None
    assert session.query(Execution).count() == 0
    row = session.query(CycleRun).one()
    assert row.plan_feasible is False
    assert row.strategies_found == 0


def test_scan_results_are_reported_honestly(config, session):
    bootstrap_capital(config, session, funded_by="us")
    report = orch_for(config, session).run_cycle()
    by_name = {s["scanner"]: s for s in report.scans}
    assert by_name["arbitrage"]["ran"] is False
    assert by_name["capital_yield"]["ran"] is True
    assert by_name["capital_yield"]["found"] == 0
    assert any("fiverr" in w for w in by_name["time_labor"]["warnings"])


# --------------------------------------------------------- legal checkpoint --
def test_a_real_offer_is_held_for_legal_review(config, manual_store, session):
    bootstrap_capital(config, session, funded_by="us")
    write_offers(manual_store, [real_offer()])

    report = orch_for(config, session).run_cycle()
    assert len(report.gated) == 1
    assert report.gated[0]["outcome"] == "APPROVAL_REQUESTED"
    assert report.gated[0]["status"] == "UNREVIEWED"
    assert report.pending_legal_approvals
    assert report.plan["solver_status"] == "NO_CLEARED_STRATEGIES"
    assert session.query(Execution).count() == 0


def test_after_legal_approval_the_strategy_is_planned(config, manual_store, session):
    bootstrap_capital(config, session, funded_by="us")
    write_offers(manual_store, [real_offer()])
    orch = orch_for(config, session)
    first = orch.run_cycle()

    gate = ApprovalGate(session)
    gate.decide(
        first.pending_legal_approvals[0],
        approve=True,
        decided_by="K after reading the offer terms",
        note="verified with the bank",
    )

    second = orch_for(config, session).run_cycle()
    assert second.gated[0]["outcome"] == "HUMAN_APPROVED"
    assert second.plan["feasible"] is True
    assert second.execution is not None
    assert second.execution["dry_run"] is True
    assert second.execution["succeeded"] == 1


def test_a_legal_rejection_keeps_the_strategy_out(config, manual_store, session):
    bootstrap_capital(config, session, funded_by="us")
    write_offers(manual_store, [real_offer()])
    orch = orch_for(config, session)
    first = orch.run_cycle()
    ApprovalGate(session).decide(
        first.pending_legal_approvals[0],
        approve=False,
        decided_by="K",
        note="the bank's T&C excludes NRIs",
    )
    second = orch_for(config, session).run_cycle()
    assert second.gated[0]["outcome"] == "HUMAN_REJECTED"
    assert second.plan["feasible"] is False


def test_pending_review_is_not_re_requested(config, manual_store, session):
    bootstrap_capital(config, session, funded_by="us")
    write_offers(manual_store, [real_offer()])
    orch_for(config, session).run_cycle()
    orch_for(config, session).run_cycle()
    assert len(ApprovalGate(session).pending()) == 1


# ------------------------------------------------------ approval checkpoint --
def test_approval_is_forced_for_the_first_weeks(config, session):
    orch = orch_for(config, session)
    assert orch._approval_forced() is True
    assert "approve_every_execution is true" in orch.approval_note()


def test_lowering_the_flag_does_nothing_before_the_mandatory_weeks(config, session):
    relaxed = config.model_copy(
        update={
            "orchestrator": config.orchestrator.model_copy(
                update={"approve_every_execution": False}
            )
        }
    )
    orch = orch_for(relaxed, session, audit_log_reviewed=True)
    assert orch._approval_forced() is True
    assert "only 0 of 4 mandatory cycles" in orch.approval_note()


def test_lowering_the_flag_needs_the_audit_log_acknowledgement(config, session):
    relaxed = config.model_copy(
        update={
            "orchestrator": config.orchestrator.model_copy(
                update={"approve_every_execution": False}
            )
        }
    )
    base = datetime(2026, 7, 6, tzinfo=timezone.utc)
    for i in range(4):
        session.add(CycleRun(week_start=base + timedelta(weeks=i), plan_feasible=True))
    session.commit()

    assert orch_for(relaxed, session, audit_log_reviewed=False)._approval_forced() is True
    assert "has not been marked reviewed" in orch_for(
        relaxed, session, audit_log_reviewed=False
    ).approval_note()

    unlocked = orch_for(relaxed, session, audit_log_reviewed=True)
    assert unlocked._approval_forced() is False
    assert "approvals relaxed" in unlocked.approval_note()


def test_forced_approval_reaches_the_stage_guard(config, session):
    orch = orch_for(config, session)
    assert orch.guard.force_approval is True
    assert orch.guard.requires_approval(ExecutionStage.STAGED, weeks_completed=99) is True
    # ...but a dry run still never asks for approval.
    assert orch.guard.requires_approval(ExecutionStage.DRY_RUN, weeks_completed=0) is False


# --------------------------------------------------- kill switch precedence --
def test_a_halted_agent_skips_the_whole_cycle(config, session):
    bootstrap_capital(config, session, funded_by="us")
    KillSwitchDaemon(config, session, actions=[]).fire(KillSwitchTrigger.MANUAL)
    report = orch_for(config, session).run_cycle()
    assert report.halted is True
    assert report.scans == []
    assert report.plan is None


def test_four_infeasible_weeks_then_the_kill_switch_fires(config, session):
    bootstrap_capital(config, session, funded_by="us")
    base = datetime(2026, 7, 6, tzinfo=timezone.utc)
    for i in range(4):
        session.add(CycleRun(week_start=base + timedelta(weeks=i), plan_feasible=False))
    session.commit()

    report = orch_for(config, session).run_cycle()
    assert report.halted is True
    assert report.halt_detail["trigger"] == "NO_VIABLE_STRATEGY"
    assert is_halted(session)


def test_infeasible_cycles_accumulate_towards_the_trigger(config, session):
    bootstrap_capital(config, session, funded_by="us")
    orch_for(config, session).run_cycle()
    daemon = KillSwitchDaemon(config, session, actions=[])
    assert daemon.evaluate().consecutive_infeasible_weeks == 1


# ------------------------------------------------------------------- status --
def test_status_exposes_the_guards_without_leaking_secrets(config, session):
    bootstrap_capital(config, session, funded_by="us")
    status = orch_for(config, session).status()
    assert status["approval_forced"] is True
    assert status["highest_permitted_stage"] == "DRY_RUN"
    assert status["capital"]["total_holdings_usd"] == "10.0000"
    assert status["hours_available"] == {"person_a": "10", "person_b": "10"}
    assert status["legal_gate"]["fail_closed"] is True
    assert "ABCDE1234F" not in str(status)
