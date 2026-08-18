"""Halt state, shared by the execution engine and the kill-switch daemon.

Once the kill switch has fired, the halt is recorded in ``kill_switch_log`` and
every execution path must refuse. Clearing the halt is a deliberate human act
(``clear_halt``) that is itself logged, not a config toggle.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import KillSwitchLog

HALT_CLEARED = "HALT_CLEARED"


def last_fired(session: Session) -> KillSwitchLog | None:
    return (
        session.execute(
            select(KillSwitchLog)
            .where(KillSwitchLog.fired.is_(True))
            .order_by(KillSwitchLog.created_at.desc())
        )
        .scalars()
        .first()
    )


def last_clear(session: Session) -> KillSwitchLog | None:
    return (
        session.execute(
            select(KillSwitchLog)
            .where(KillSwitchLog.trigger == HALT_CLEARED)
            .order_by(KillSwitchLog.created_at.desc())
        )
        .scalars()
        .first()
    )


def is_halted(session: Session) -> bool:
    """Halted unless a clear was *recorded after* the most recent firing.

    Ordering is by ``created_at`` (real insertion time), not ``occurred_at``: the
    daemon's clock is injectable and a sandbox run may stamp a firing with a
    simulated future date, which must not make a later real clear look earlier.
    """
    fired = last_fired(session)
    if fired is None:
        return False
    cleared = last_clear(session)
    if cleared is None:
        return True
    return cleared.created_at <= fired.created_at


def halt_reason(session: Session) -> str | None:
    if not is_halted(session):
        return None
    fired = last_fired(session)
    return f"{fired.trigger}: {fired.detail or 'no detail recorded'}"


def clear_halt(session: Session, *, cleared_by: str, note: str) -> KillSwitchLog:
    """Resume after a halt. Requires a named human and a reason."""
    if not cleared_by.strip() or not note.strip():
        raise ValueError("clearing a halt requires a named human and a written reason")
    row = KillSwitchLog(
        trigger=HALT_CLEARED,
        fired=False,
        condition_snapshot={"cleared_by": cleared_by},
        actions=[],
        succeeded=True,
        detail=note,
        occurred_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.commit()
    return row
