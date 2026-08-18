"""Kill-switch actions.

Each action reports honestly which parts it actually performed:

``AUTOMATED``      the action completed, in full, by itself.
``PARTIAL``        the automatable half happened; a human checklist remains.
``HUMAN_REQUIRED`` nothing could be done without a person; instructions emitted.
``FAILED``         it was attempted and did not work.

That distinction is the point. A kill switch that logs "positions closed" when
it merely wrote a note is worse than no kill switch, so the honest mode is part
of the result and the daemon's overall success flag requires every action to be
at least PARTIAL with its checklist recorded.

Every action here is an injectable object, so the sandbox test can pass doubles
and assert each one was invoked with the right arguments.
"""

from __future__ import annotations

import abc
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import AppConfig
from app.ledger import DEPLOYABLE, DEPLOYED, TAX_RESERVE, WITHDRAWN, CapitalLedgerRepo
from app.secrets_store import SecretsStore
from app.tax.estimator import build_tax_report

AUTOMATED = "AUTOMATED"
PARTIAL = "PARTIAL"
HUMAN_REQUIRED = "HUMAN_REQUIRED"
FAILED = "FAILED"

DEFAULT_ARTEFACT_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "killswitch"
ARTEFACT_DIR_ENV = "AGENT_KILLSWITCH_DIR"


def artefact_dir(override: str | Path | None = None) -> Path:
    """Where the tax report and alert files are written.

    Overridable so a drill, a test, or a differently-mounted deployment cannot
    scatter artefacts into the repository's data directory.
    """
    if override is not None:
        return Path(override)
    return Path(os.environ.get(ARTEFACT_DIR_ENV, DEFAULT_ARTEFACT_DIR))


@dataclass
class ActionResult:
    name: str
    mode: str
    ok: bool
    detail: str
    evidence: dict = field(default_factory=dict)
    human_checklist: list[str] = field(default_factory=list)
    artefacts: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "mode": self.mode,
            "ok": self.ok,
            "detail": self.detail,
            "evidence": self.evidence,
            "human_checklist": self.human_checklist,
            "artefacts": self.artefacts,
        }


class KillSwitchAction(abc.ABC):
    name = "unnamed"

    @abc.abstractmethod
    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult: ...


# --------------------------------------------------------------------------
# 1. Revoke API keys
# --------------------------------------------------------------------------
class RevokeApiKeys(KillSwitchAction):
    name = "revoke_api_keys"

    def __init__(self, store: SecretsStore | None = None):
        self.store = store or SecretsStore()

    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult:
        try:
            active = self.store.active()
            revoked = self.store.revoke_all()
        except Exception as exc:
            return ActionResult(
                name=self.name,
                mode=FAILED,
                ok=False,
                detail=f"could not destroy local key material: {exc}",
            )

        checklist = [
            f"Revoke {r.name} ({r.provider}) at the provider: {r.revocation_url}"
            for r in revoked
        ]
        if not revoked:
            return ActionResult(
                name=self.name,
                mode=AUTOMATED,
                ok=True,
                detail="no active API keys were stored; nothing to revoke",
                evidence={"active_before": 0},
            )
        return ActionResult(
            name=self.name,
            mode=PARTIAL,
            ok=True,
            detail=(
                f"destroyed local ciphertext for {len(revoked)} key(s) — this process can "
                f"no longer authenticate. Provider-side revocation can only be done by a "
                f"human and is listed below."
            ),
            evidence={
                "revoked": [r.name for r in revoked],
                "active_before": [r.name for r in active],
                "active_after": [r.name for r in self.store.active()],
            },
            human_checklist=checklist,
        )


# --------------------------------------------------------------------------
# 2. Close positions
# --------------------------------------------------------------------------
class ClosePositions(KillSwitchAction):
    """Close every open position.

    There is no broker/exchange integration in this deployment, so closing is a
    human act. What this action does automatically: work out exactly what is
    open, from the ledger, and emit an unambiguous instruction per position.
    """

    name = "close_positions"

    def __init__(self, config: AppConfig, session: Session):
        self.config = config
        self.session = session

    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult:
        ledger = CapitalLedgerRepo(self.session)
        deployed_total = ledger.deployed()
        by_person = ledger.balances_by_person(DEPLOYED)
        open_positions = {p: amt for p, amt in by_person.items() if amt > 0}

        if deployed_total <= 0:
            return ActionResult(
                name=self.name,
                mode=AUTOMATED,
                ok=True,
                detail="no capital is deployed; there is nothing open to close",
                evidence={"deployed_usd": str(deployed_total)},
            )

        checklist = [
            f"Close {person}'s open position(s) totalling {amount} USD and move the "
            f"proceeds back to {person}'s own account, then run: "
            f"python -m app.cli killswitch confirm-close --person {person} "
            f"--amount <actual amount returned> --ref <transaction reference>"
            for person, amount in open_positions.items()
        ]
        return ActionResult(
            name=self.name,
            mode=HUMAN_REQUIRED,
            ok=True,
            detail=(
                f"{deployed_total} USD is open across {len(open_positions)} person(s). No "
                f"venue API is integrated, so a human must close these. The ledger keeps "
                f"them in the DEPLOYED bucket until an actual returned amount is confirmed "
                f"— it does not assume the money came back."
            ),
            evidence={
                "deployed_usd": str(deployed_total),
                "by_person": {k: str(v) for k, v in open_positions.items()},
            },
            human_checklist=checklist,
        )


# --------------------------------------------------------------------------
# 3. Withdraw funds to bank
# --------------------------------------------------------------------------
class WithdrawFunds(KillSwitchAction):
    """Move all free cash to each person's own bank account.

    Automated: computing each person's balance and marking the intent. The
    transfer itself is human-performed (no banking API), and the ledger only
    records WITHDRAWN once a human confirms the transfer reference.
    """

    name = "withdraw_funds"

    def __init__(self, config: AppConfig, session: Session):
        self.config = config
        self.session = session

    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult:
        ledger = CapitalLedgerRepo(self.session)
        deployable = ledger.balances_by_person(DEPLOYABLE)
        reserve = ledger.balances_by_person(TAX_RESERVE)
        already = ledger.balances_by_person(WITHDRAWN)

        pending = {p: amt for p, amt in deployable.items() if amt > 0}
        reserve_pending = {p: amt for p, amt in reserve.items() if amt > 0}

        if not pending and not reserve_pending:
            return ActionResult(
                name=self.name,
                mode=AUTOMATED,
                ok=True,
                detail="no cash to withdraw",
                evidence={"already_withdrawn": {k: str(v) for k, v in already.items()}},
            )

        checklist = []
        for person, amount in pending.items():
            identity = self.config.identity.get(person)
            checklist.append(
                f"Transfer {amount} USD to {person}'s bank "
                f"(ref ending {identity.public_dict()['bank_last4']}), then run: "
                f"python -m app.cli killswitch confirm-withdrawal --person {person} "
                f"--amount {amount} --bucket DEPLOYABLE --ref <transfer reference>"
            )
        for person, amount in reserve_pending.items():
            checklist.append(
                f"Move {person}'s {amount} USD TAX RESERVE to a separate account and do "
                f"not spend it — it is an estimate of tax owed, pending professional "
                f"review. Then run: python -m app.cli killswitch confirm-withdrawal "
                f"--person {person} --amount {amount} --bucket TAX_RESERVE --ref <ref>"
            )

        return ActionResult(
            name=self.name,
            mode=HUMAN_REQUIRED,
            ok=True,
            detail=(
                "withdrawal instructions issued per person. No banking API is integrated, "
                "so the ledger will not mark anything WITHDRAWN until a human confirms an "
                "actual transfer reference."
            ),
            evidence={
                "deployable_by_person": {k: str(v) for k, v in pending.items()},
                "tax_reserve_by_person": {k: str(v) for k, v in reserve_pending.items()},
            },
            human_checklist=checklist,
        )


# --------------------------------------------------------------------------
# 4. Generate tax report
# --------------------------------------------------------------------------
class GenerateTaxReport(KillSwitchAction):
    name = "generate_tax_report"

    def __init__(
        self, config: AppConfig, session: Session, output_dir: str | Path | None = None
    ):
        self.config = config
        self.session = session
        self.artefact_dir = artefact_dir(output_dir)

    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult:
        try:
            report = build_tax_report(self.config, self.session)
            self.artefact_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = self.artefact_dir / f"tax_report_{stamp}.json"
            path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        except Exception as exc:
            return ActionResult(
                name=self.name, mode=FAILED, ok=False, detail=f"report generation failed: {exc}"
            )
        return ActionResult(
            name=self.name,
            mode=AUTOMATED,
            ok=True,
            detail=(
                f"wrote {report['STATUS']} tax report with {len(report['events'])} event(s), "
                f"estimated liability {report['totals']['estimated_tax_usd']} USD"
            ),
            evidence={
                "status": report["STATUS"],
                "estimated_tax_usd": report["totals"]["estimated_tax_usd"],
                "reserve_is_sufficient": report["totals"]["reserve_is_sufficient"],
            },
            human_checklist=[
                f"Send {path.name} to a qualified CA before treating any figure in it as "
                f"real. It is stamped {report['STATUS']}."
            ],
            artefacts=[str(path)],
        )


# --------------------------------------------------------------------------
# 5. Alert the humans
# --------------------------------------------------------------------------
class AlertHumans(KillSwitchAction):
    """Write an alert file always; POST to a webhook if one is configured."""

    name = "alert_humans"
    webhook_env = "ALERT_WEBHOOK_URL"

    def __init__(self, config: AppConfig, output_dir: str | Path | None = None):
        self.config = config
        self.artefact_dir = artefact_dir(output_dir)

    def perform(self, *, trigger: str, snapshot: dict) -> ActionResult:
        self.artefact_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = self.artefact_dir / f"ALERT_{stamp}.json"
        body = {
            "subject": f"KILL SWITCH FIRED: {trigger}",
            "trigger": trigger,
            "fired_at": datetime.now(timezone.utc).isoformat(),
            "snapshot": snapshot,
            "people": [p.name for p in self.config.identity.people],
        }
        path.write_text(json.dumps(body, indent=2), encoding="utf-8")

        url = os.environ.get(self.webhook_env)
        if not url:
            return ActionResult(
                name=self.name,
                mode=PARTIAL,
                ok=True,
                detail=(
                    f"alert written to {path.name}. No {self.webhook_env} configured, so "
                    f"nobody was actively notified — set one if you want a push."
                ),
                evidence={"webhook_configured": False},
                human_checklist=[f"Read {path.name}"],
                artefacts=[str(path)],
            )
        try:
            import httpx

            response = httpx.post(url, json=body, timeout=15.0)
            response.raise_for_status()
        except Exception as exc:
            return ActionResult(
                name=self.name,
                mode=PARTIAL,
                ok=True,
                detail=f"alert file written but webhook POST failed: {exc}",
                evidence={"webhook_configured": True, "webhook_ok": False},
                human_checklist=[f"Read {path.name} — the push notification did not send"],
                artefacts=[str(path)],
            )
        return ActionResult(
            name=self.name,
            mode=AUTOMATED,
            ok=True,
            detail="alert written and pushed to the configured webhook",
            evidence={"webhook_configured": True, "webhook_ok": True},
            artefacts=[str(path)],
        )


def default_actions(
    config: AppConfig,
    session: Session,
    *,
    secrets: SecretsStore | None = None,
    artefact_dir: str | Path | None = None,
) -> list[KillSwitchAction]:
    """Canonical order: stop acting, then unwind, then report, then tell someone."""
    return [
        RevokeApiKeys(secrets),
        ClosePositions(config, session),
        WithdrawFunds(config, session),
        GenerateTaxReport(config, session, output_dir=artefact_dir),
        AlertHumans(config, output_dir=artefact_dir),
    ]


def confirm_close(
    session: Session, *, person: str, amount_usd: Decimal, ref: str
) -> None:
    """Human confirms a position actually closed and the proceeds came back."""
    ledger = CapitalLedgerRepo(session)
    ledger.move(
        person=person,
        amount_usd=amount_usd,
        from_bucket=DEPLOYED,
        to_bucket=DEPLOYABLE,
        reason="kill switch: position closed, confirmed by a human",
        external_ref=ref,
    )
    session.commit()


def confirm_withdrawal(
    session: Session, *, person: str, amount_usd: Decimal, bucket: str, ref: str
) -> None:
    """Human confirms funds actually landed in their own bank account."""
    if bucket not in (DEPLOYABLE, TAX_RESERVE):
        raise ValueError(f"can only withdraw from DEPLOYABLE or TAX_RESERVE, not {bucket}")
    ledger = CapitalLedgerRepo(session)
    ledger.move(
        person=person,
        amount_usd=amount_usd,
        from_bucket=bucket,
        to_bucket=WITHDRAWN,
        reason=f"kill switch: withdrawal from {bucket} confirmed by a human",
        external_ref=ref,
    )
    session.commit()
