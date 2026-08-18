"""Phase 5 — kill switch, verified end-to-end in a sandbox.

Every trigger is exercised with a fake clock / fake ledger state, and every
action is verified twice: once with recording doubles (was it called, in what
order) and once for real against temp directories and a temp secrets file (did
it actually do the thing).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.killswitch.actions import (
    AUTOMATED,
    FAILED,
    HUMAN_REQUIRED,
    PARTIAL,
    ActionResult,
    AlertHumans,
    ClosePositions,
    GenerateTaxReport,
    KillSwitchAction,
    RevokeApiKeys,
    WithdrawFunds,
    confirm_close,
    confirm_withdrawal,
    default_actions,
)
from app.killswitch.daemon import KillSwitchDaemon
from app.killswitch.state import clear_halt, halt_reason, is_halted
from app.ledger import DEPLOYABLE, DEPLOYED, TAX_RESERVE, WITHDRAWN, CapitalLedgerRepo
from app.models.db_models import CycleRun, KillSwitchLog
from app.models.enums import KillSwitchTrigger
from app.secrets_store import SecretsStore
from app.tax.estimator import TaxEstimator

BEFORE_DEADLINE = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
AFTER_DEADLINE = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class RecordingAction(KillSwitchAction):
    def __init__(self, name, *, ok=True, raises=False):
        self.name = name
        self.ok = ok
        self.raises = raises
        self.calls: list[dict] = []

    def perform(self, *, trigger, snapshot):
        self.calls.append({"trigger": trigger, "snapshot": snapshot})
        if self.raises:
            raise RuntimeError(f"{self.name} exploded")
        return ActionResult(
            name=self.name, mode=AUTOMATED, ok=self.ok, detail=f"{self.name} ran"
        )


def seed(session, *, deployable="4", deployed="0", reserve="2", person="person_a"):
    ledger = CapitalLedgerRepo(session)
    if Decimal(deployable) > 0:
        ledger.credit(person=person, amount_usd=Decimal(deployable), reason="seed")
    if Decimal(deployed) > 0:
        ledger.credit(
            person=person, amount_usd=Decimal(deployed), reason="seed", bucket=DEPLOYED
        )
    if Decimal(reserve) > 0:
        ledger.credit(
            person=person, amount_usd=Decimal(reserve), reason="seed", bucket=TAX_RESERVE
        )
    session.commit()
    return ledger


# ------------------------------------------------------------- conditions ----
def test_no_trigger_when_everything_is_healthy(config, session):
    seed(session, deployable="20", reserve="5")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    conditions = daemon.evaluate()
    assert conditions.trigger() is None
    assert not conditions.deadline_breached
    assert not conditions.floor_breached
    assert not conditions.no_viable_strategy


def test_fake_deadline_triggers(config, session):
    seed(session, deployable="20", reserve="5")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: AFTER_DEADLINE)
    assert daemon.evaluate().trigger() is KillSwitchTrigger.HARD_DEADLINE


def test_fake_capital_floor_breach_triggers(config, session):
    seed(session, deployable="3", reserve="1")  # 4 total, floor is 5
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    conditions = daemon.evaluate()
    assert conditions.total_holdings_usd == Decimal("4.0000")
    assert conditions.trigger() is KillSwitchTrigger.CAPITAL_FLOOR_BREACH


def test_deployed_capital_counts_towards_the_floor(config, session):
    """Money in an open position is not lost, so it must not trip the floor."""
    seed(session, deployable="0", deployed="10", reserve="0")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    assert daemon.evaluate().trigger() is None


def test_no_viable_strategy_for_n_weeks_triggers(config, session):
    seed(session, deployable="20", reserve="5")
    base = datetime(2026, 7, 6, tzinfo=timezone.utc)
    for i in range(config.agent.no_viable_strategy_weeks):
        session.add(CycleRun(week_start=base + timedelta(weeks=i), plan_feasible=False))
    session.commit()
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    conditions = daemon.evaluate()
    assert conditions.consecutive_infeasible_weeks == 4
    assert conditions.trigger() is KillSwitchTrigger.NO_VIABLE_STRATEGY


def test_a_feasible_week_resets_the_counter(config, session):
    seed(session, deployable="20", reserve="5")
    base = datetime(2026, 7, 6, tzinfo=timezone.utc)
    for i, feasible in enumerate([False, False, True, False]):
        session.add(
            CycleRun(week_start=base + timedelta(weeks=i), plan_feasible=feasible)
        )
    session.commit()
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    assert daemon.evaluate().consecutive_infeasible_weeks == 1


def test_deadline_wins_over_other_triggers(config, session):
    seed(session, deployable="0", reserve="0")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: AFTER_DEADLINE)
    assert daemon.evaluate().trigger() is KillSwitchTrigger.HARD_DEADLINE


# ------------------------------------------------------- firing with doubles --
def test_every_action_is_invoked_in_order(config, session):
    seed(session, deployable="20", reserve="5")
    actions = [
        RecordingAction("revoke_api_keys"),
        RecordingAction("close_positions"),
        RecordingAction("withdraw_funds"),
        RecordingAction("generate_tax_report"),
        RecordingAction("alert_humans"),
    ]
    daemon = KillSwitchDaemon(config, session, actions=actions, now=lambda: AFTER_DEADLINE)
    conditions, report = daemon.run_once()

    assert report is not None
    assert report.trigger == KillSwitchTrigger.HARD_DEADLINE.value
    assert report.ok
    for action in actions:
        assert len(action.calls) == 1, f"{action.name} was not invoked exactly once"
        assert action.calls[0]["trigger"] == KillSwitchTrigger.HARD_DEADLINE.value
    assert [a.name for a in report.actions] == [
        "revoke_api_keys",
        "close_positions",
        "withdraw_funds",
        "generate_tax_report",
        "alert_humans",
    ]


def test_a_failing_action_does_not_abort_the_teardown(config, session):
    seed(session, deployable="20", reserve="5")
    boom = RecordingAction("close_positions", raises=True)
    after = RecordingAction("alert_humans")
    daemon = KillSwitchDaemon(
        config,
        session,
        actions=[RecordingAction("revoke_api_keys"), boom, after],
        now=lambda: AFTER_DEADLINE,
    )
    _, report = daemon.run_once()
    assert after.calls, "actions after the failure must still run"
    assert not report.ok
    failed = [a for a in report.actions if a.mode == FAILED]
    assert failed and "exploded" in failed[0].detail


def test_halt_is_recorded_before_actions_run(config, session):
    seed(session, deployable="20", reserve="5")

    class ChecksHalt(KillSwitchAction):
        name = "checks_halt"

        def perform(self, *, trigger, snapshot):
            # The halt must already be in force while we are still unwinding.
            return ActionResult(
                name=self.name, mode=AUTOMATED, ok=is_halted(session), detail="checked"
            )

    daemon = KillSwitchDaemon(
        config, session, actions=[ChecksHalt()], now=lambda: AFTER_DEADLINE
    )
    _, report = daemon.run_once()
    assert report.actions[0].ok is True


def test_firing_is_idempotent_while_halted(config, session):
    seed(session, deployable="20", reserve="5")
    action = RecordingAction("revoke_api_keys")
    daemon = KillSwitchDaemon(config, session, actions=[action], now=lambda: AFTER_DEADLINE)
    daemon.run_once()
    conditions, report = daemon.run_once()
    assert report is None
    assert conditions.already_halted
    assert len(action.calls) == 1


def test_healthy_evaluations_are_logged_too(config, session):
    seed(session, deployable="20", reserve="5")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: BEFORE_DEADLINE)
    daemon.run_once()
    row = session.query(KillSwitchLog).one()
    assert row.fired is False
    assert row.detail == "evaluated: no trigger"


# ---------------------------------------------------- real actions, sandbox --
@pytest.fixture()
def artefacts(tmp_path) -> Path:
    return tmp_path / "ks"


def test_revoke_api_keys_really_destroys_local_material(config, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SECRETS_PATH", str(tmp_path / "secrets.json"))
    store = SecretsStore()
    store.put(
        "broker_key",
        "super-secret-value",
        provider="ExampleBroker",
        revocation_url="https://broker.test/api-keys",
    )
    assert store.get("broker_key") == "super-secret-value"

    result = RevokeApiKeys(store).perform(trigger="MANUAL", snapshot={})
    assert result.ok
    assert result.mode == PARTIAL  # provider-side revocation is a human step
    assert result.evidence["active_after"] == []
    assert any("broker.test/api-keys" in item for item in result.human_checklist)
    with pytest.raises(PermissionError, match="was revoked"):
        store.get("broker_key")
    raw = json.loads(Path(store.path).read_text(encoding="utf-8"))
    assert raw["secrets"]["broker_key"]["ciphertext"] == ""


def test_revoke_with_no_keys_is_clean(config, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SECRETS_PATH", str(tmp_path / "secrets.json"))
    result = RevokeApiKeys(SecretsStore()).perform(trigger="MANUAL", snapshot={})
    assert result.mode == AUTOMATED
    assert result.ok


def test_secrets_require_a_revocation_url(config, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SECRETS_PATH", str(tmp_path / "secrets.json"))
    with pytest.raises(ValueError, match="revocation_url is mandatory"):
        SecretsStore().put("k", "v", provider="p", revocation_url="")


def test_close_positions_reports_exactly_what_is_open(config, session):
    seed(session, deployable="1", deployed="6", reserve="0")
    result = ClosePositions(config, session).perform(trigger="MANUAL", snapshot={})
    assert result.mode == HUMAN_REQUIRED
    assert result.evidence["deployed_usd"] == "6.0000"
    assert result.evidence["by_person"] == {"person_a": "6.0000"}
    assert any("confirm-close" in item for item in result.human_checklist)


def test_close_positions_is_a_noop_when_nothing_is_open(config, session):
    seed(session, deployable="5", deployed="0", reserve="0")
    result = ClosePositions(config, session).perform(trigger="MANUAL", snapshot={})
    assert result.mode == AUTOMATED
    assert "nothing open" in result.detail


def test_withdraw_funds_lists_every_person_and_the_reserve(config, session):
    seed(session, deployable="4", reserve="2", person="person_a")
    ledger = CapitalLedgerRepo(session)
    ledger.credit(person="person_b", amount_usd=Decimal("3"), reason="seed")
    session.commit()
    result = WithdrawFunds(config, session).perform(trigger="MANUAL", snapshot={})
    assert result.mode == HUMAN_REQUIRED
    assert set(result.evidence["deployable_by_person"]) == {"person_a", "person_b"}
    assert result.evidence["tax_reserve_by_person"] == {"person_a": "2.0000"}
    assert any("do not spend it" in item for item in result.human_checklist)
    # Only last4 of the bank reference ever appears in an instruction.
    assert not any("000111222333" in item for item in result.human_checklist)


def test_confirmed_close_and_withdrawal_move_the_ledger(config, session):
    ledger = seed(session, deployable="0", deployed="6", reserve="0")
    confirm_close(session, person="person_a", amount_usd=Decimal("5.5"), ref="CLOSE-1")
    assert ledger.deployed() == Decimal("0.5000")
    assert ledger.deployable() == Decimal("5.5000")
    confirm_withdrawal(
        session,
        person="person_a",
        amount_usd=Decimal("5.5"),
        bucket=DEPLOYABLE,
        ref="NEFT-1",
    )
    assert ledger.deployable() == Decimal("0.0000")
    assert ledger.balance(bucket=WITHDRAWN) == Decimal("5.5000")
    # Withdrawn money is out of the agent's reach and no longer working capital.
    assert ledger.total_holdings() == Decimal("0.5000")


def test_withdrawal_from_a_bogus_bucket_is_refused(config, session):
    seed(session, deployable="1", deployed="1", reserve="0")
    with pytest.raises(ValueError, match="can only withdraw"):
        confirm_withdrawal(
            session, person="person_a", amount_usd=Decimal("1"), bucket=DEPLOYED, ref="x"
        )


def test_tax_report_is_written_and_stamped_unreviewed(config, session, artefacts):
    seed(session, deployable="10", reserve="3")
    TaxEstimator(config, session).record_event(
        person="person_a",
        jurisdiction="IN",
        gross_usd=Decimal("10"),
        event_type="capital_yield:BANK_BONUS",
    )
    session.commit()

    result = GenerateTaxReport(config, session, artefacts).perform(
        trigger="MANUAL", snapshot={}
    )
    assert result.mode == AUTOMATED and result.ok
    assert result.evidence["status"] == "UNREVIEWED — DO NOT FILE"
    path = Path(result.artefacts[0])
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["totals"]["estimated_tax_usd"] == "3.0000"  # 30% of 10
    assert payload["reviewed_by_professional"] is False
    assert "FIRST-PASS ESTIMATE" in payload["DISCLAIMER"]
    assert payload["by_person"][0]["identity"]["pan_last4"] == "234F"
    assert "ABCDE1234F" not in path.read_text(encoding="utf-8")


def test_alert_is_written_even_without_a_webhook(config, artefacts, monkeypatch):
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    result = AlertHumans(config, artefacts).perform(
        trigger="HARD_DEADLINE", snapshot={"x": 1}
    )
    assert result.mode == PARTIAL and result.ok
    assert result.evidence["webhook_configured"] is False
    body = json.loads(Path(result.artefacts[0]).read_text(encoding="utf-8"))
    assert body["trigger"] == "HARD_DEADLINE"
    assert body["people"] == ["person_a", "person_b"]


def test_full_default_teardown_runs_every_step_for_real(
    config, session, tmp_path, monkeypatch
):
    """The verification-checklist run: keys, positions, funds, tax report, alert."""
    monkeypatch.setenv("AGENT_SECRETS_PATH", str(tmp_path / "secrets.json"))
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    artefact_dir = tmp_path / "ks"

    store = SecretsStore()
    store.put(
        "exchange_key",
        "value",
        provider="ExampleExchange",
        revocation_url="https://exchange.test/keys",
    )
    seed(session, deployable="4", deployed="6", reserve="3")
    TaxEstimator(config, session).record_event(
        person="person_a",
        jurisdiction="IN",
        gross_usd=Decimal("2"),
        event_type="capital_yield:BANK_BONUS",
    )
    session.commit()

    daemon = KillSwitchDaemon(
        config,
        session,
        actions=default_actions(config, session, secrets=store, artefact_dir=artefact_dir),
        now=lambda: AFTER_DEADLINE,
    )
    _, report = daemon.run_once()

    assert report is not None and report.ok
    modes = {a.name: a.mode for a in report.actions}
    assert modes == {
        "revoke_api_keys": PARTIAL,
        "close_positions": HUMAN_REQUIRED,
        "withdraw_funds": HUMAN_REQUIRED,
        "generate_tax_report": AUTOMATED,
        "alert_humans": PARTIAL,
    }
    # keys really gone
    assert store.active() == []
    # artefacts really written
    written = sorted(p.name for p in artefact_dir.iterdir())
    assert any(n.startswith("tax_report_") for n in written)
    assert any(n.startswith("ALERT_") for n in written)
    # the human still has an explicit, non-empty checklist
    assert len(report.outstanding_human_steps) >= 4
    # and the halt is in force and auditable
    assert is_halted(session)
    assert "HARD_DEADLINE" in halt_reason(session)
    log = session.query(KillSwitchLog).filter(KillSwitchLog.fired.is_(True)).one()
    assert log.succeeded is True
    assert len(log.actions) == 5


# ------------------------------------------------------------------- halts --
def test_clearing_a_halt_requires_a_name_and_a_reason(config, session):
    seed(session, deployable="20", reserve="5")
    KillSwitchDaemon(config, session, actions=[], now=lambda: AFTER_DEADLINE).run_once()
    assert is_halted(session)
    with pytest.raises(ValueError, match="named human and a written reason"):
        clear_halt(session, cleared_by="", note="")
    clear_halt(session, cleared_by="K", note="deadline extended by agreement")
    assert not is_halted(session)
    assert halt_reason(session) is None


def test_a_second_firing_re_halts_after_a_clear(config, session):
    seed(session, deployable="20", reserve="5")
    daemon = KillSwitchDaemon(config, session, actions=[], now=lambda: AFTER_DEADLINE)
    daemon.run_once()
    clear_halt(session, cleared_by="K", note="reviewed")
    assert not is_halted(session)
    daemon.fire(KillSwitchTrigger.MANUAL)
    assert is_halted(session)
