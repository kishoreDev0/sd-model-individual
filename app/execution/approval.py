"""The human approval gate.

An approval is a **row in the database**, written by a human through the CLI or
the admin API. :meth:`ApprovalGate.wait_for` genuinely blocks — it polls the row
until someone decides, or until the deadline passes, and a deadline expiry is a
*rejection*, never a pass.

There is no ``auto_approve`` flag, no confidence threshold that skips this, and
no environment variable that turns it off. The only way past it is a person
recording a decision under their own name.
"""

from __future__ import annotations

import os
import time as _time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import Approval
from app.models.enums import ApprovalStatus

DEFAULT_TIMEOUT_S = 3600.0
DEFAULT_POLL_S = 2.0


class ApprovalRejected(RuntimeError):
    pass


class ApprovalTimeout(RuntimeError):
    """Nobody decided in time. Treated as a refusal."""


class ApprovalGate:
    def __init__(
        self,
        session: Session,
        *,
        sleep: Callable[[float], None] = _time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.session = session
        self._sleep = sleep
        self._now = now

    # -- requesting ---------------------------------------------------------
    def request(
        self,
        *,
        subject_kind: str,
        subject_id: str,
        person: str,
        summary: str,
        details: dict | None = None,
        expires_in_s: float | None = DEFAULT_TIMEOUT_S,
    ) -> Approval:
        approval = Approval(
            subject_kind=subject_kind,
            subject_id=subject_id,
            person=person,
            summary=summary,
            details=details or {},
            status=ApprovalStatus.PENDING.value,
            # `is not None` matters: expires_in_s=0 means "already expired", which
            # must not be read as "never expires".
            expires_at=(
                self._now() + timedelta(seconds=expires_in_s)
                if expires_in_s is not None
                else None
            ),
        )
        self.session.add(approval)
        self.session.commit()
        return approval

    # -- deciding -----------------------------------------------------------
    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str,
        note: str = "",
        result: dict | None = None,
    ) -> Approval:
        """Record a human decision.

        ``result`` carries what the human observed when the approval is also the
        channel for reporting an execution step's real outcome (amount actually
        received, external reference).
        """
        if not decided_by.strip():
            raise ValueError("decided_by must name the human making this decision")
        approval = self.session.get(Approval, approval_id)
        if approval is None:
            raise KeyError(f"no approval {approval_id!r}")
        if approval.status != ApprovalStatus.PENDING.value:
            raise ValueError(
                f"approval {approval_id} is already {approval.status}; decisions are final"
            )
        approval.status = (
            ApprovalStatus.APPROVED.value if approve else ApprovalStatus.REJECTED.value
        )
        approval.decided_by = decided_by
        approval.decided_at = self._now()
        approval.decision_note = note
        if result is not None:
            details = dict(approval.details or {})
            details["result"] = {**result, "reported_by": decided_by}
            approval.details = details
        self.session.commit()
        return approval

    # -- blocking wait ------------------------------------------------------
    def wait_for(
        self,
        approval_id: str,
        *,
        timeout_s: float | None = None,
        poll_s: float = DEFAULT_POLL_S,
    ) -> Approval:
        """Block until a human decides. Raises on rejection or timeout."""
        approval = self.session.get(Approval, approval_id)
        if approval is None:
            raise KeyError(f"no approval {approval_id!r}")

        deadline = None
        if timeout_s is not None:
            deadline = self._now() + timedelta(seconds=timeout_s)
        elif approval.expires_at is not None:
            # SQLite hands back naive datetimes; assume UTC rather than crash on
            # an aware/naive comparison mid-wait.
            deadline = approval.expires_at
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)

        while True:
            self.session.refresh(approval)
            if approval.status == ApprovalStatus.APPROVED.value:
                return approval
            if approval.status == ApprovalStatus.REJECTED.value:
                raise ApprovalRejected(
                    f"approval {approval_id} was refused by {approval.decided_by}: "
                    f"{approval.decision_note or '(no note)'}"
                )
            if approval.status == ApprovalStatus.EXPIRED.value:
                raise ApprovalTimeout(f"approval {approval_id} had already expired")
            if deadline is not None and self._now() >= deadline:
                approval.status = ApprovalStatus.EXPIRED.value
                approval.decided_at = self._now()
                approval.decision_note = "expired without a decision — treated as refusal"
                self.session.commit()
                raise ApprovalTimeout(
                    f"nobody decided approval {approval_id} before {deadline.isoformat()}; "
                    f"treating silence as refusal"
                )
            self._sleep(poll_s)

    # -- convenience --------------------------------------------------------
    def request_and_wait(self, *, timeout_s: float | None = None, **kwargs) -> Approval:
        approval = self.request(**kwargs)
        return self.wait_for(approval.id, timeout_s=timeout_s)

    def pending(self) -> list[Approval]:
        return list(
            self.session.execute(
                select(Approval)
                .where(Approval.status == ApprovalStatus.PENDING.value)
                .order_by(Approval.created_at)
            )
            .scalars()
            .all()
        )

    def latest_for(self, subject_kind: str, subject_id: str) -> Approval | None:
        return self.session.execute(
            select(Approval)
            .where(Approval.subject_kind == subject_kind, Approval.subject_id == subject_id)
            .order_by(Approval.created_at.desc())
        ).scalars().first()


def confirm_on_terminal(prompt: str) -> bool:
    """Interactive fallback for a human sitting at the CLI.

    Refuses to run when stdin is not a TTY: in a daemon or CI context there is no
    human to answer, and returning True there would silently defeat the gate.
    """
    import sys

    if not sys.stdin.isatty():
        raise ApprovalTimeout(
            "no TTY available for interactive approval; use the CLI/admin API so the "
            "decision is recorded against a named human"
        )
    if os.environ.get("AGENT_NONINTERACTIVE") == "1":
        raise ApprovalTimeout("AGENT_NONINTERACTIVE=1 — refusing to assume approval")
    answer = input(f"{prompt}\nType exactly APPROVE to proceed: ")
    return answer.strip() == "APPROVE"
