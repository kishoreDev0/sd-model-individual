"""Which deployment this process is, and a guard against mixing them.

Why this exists: in dev you will exercise the *live* execution path — the
approval gates, the ledger writes, the settlement maths, the tax events — by
typing in numbers yourself. Those numbers are made up. That is fine, and it is
the only way to see the machinery work without real money.

What is not fine is a made-up ledger row ending up in the production ledger, or a
production tax report built on dev figures. So:

* ``AGENT_ENVIRONMENT`` is ``dev`` or ``prod``. It defaults to **prod**, because
  the fail-safe direction is to apply the strictest rules when unsure.
* The first process to touch a database **claims** it by writing a row to
  ``deployment``. Any later process running under a different environment is
  refused, loudly, before it can read or write a single ledger row.
* Every tax report and health response states the environment, and a dev report
  is stamped ``DEV — SYNTHETIC DATA`` rather than merely ``UNREVIEWED``.

There is no flag that lets a prod process write to a dev database. Point it at a
different ``DATABASE_URL`` instead.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import Deployment

DEV = "dev"
PROD = "prod"
VALID = (DEV, PROD)
ENV_VAR = "AGENT_ENVIRONMENT"


class EnvironmentMismatch(RuntimeError):
    """The database belongs to a different environment. Never downgraded."""


def current() -> str:
    """The environment this process is running as. Defaults to prod."""
    raw = (os.environ.get(ENV_VAR) or PROD).strip().lower()
    if raw not in VALID:
        raise EnvironmentMismatch(
            f"{ENV_VAR}={raw!r} is not one of {VALID}. Refusing to guess which set of "
            f"rules applies."
        )
    return raw


def is_dev() -> bool:
    return current() == DEV


def is_prod() -> bool:
    return current() == PROD


def claimed_by(session: Session) -> Deployment | None:
    return (
        session.execute(select(Deployment).order_by(Deployment.claimed_at)).scalars().first()
    )


def claim(session: Session, *, claimed_by_whom: str = "", note: str = "") -> Deployment:
    """Record which environment owns this database, or verify the existing claim."""
    env = current()
    existing = claimed_by(session)
    if existing is not None:
        if existing.environment != env:
            raise EnvironmentMismatch(
                f"this database was claimed by the {existing.environment!r} deployment on "
                f"{existing.claimed_at.isoformat()}, but this process is {env!r}. Dev "
                f"figures are made up and must never mix with production ones — point "
                f"DATABASE_URL at a different database."
            )
        return existing
    row = Deployment(
        environment=env,
        claimed_at=datetime.now(timezone.utc),
        claimed_by=claimed_by_whom or os.environ.get("HOSTNAME", "unknown"),
        note=note,
    )
    session.add(row)
    session.commit()
    return row


def assert_matches(session: Session) -> str:
    """Raise unless this process may use this database. Returns the environment."""
    env = current()
    existing = claimed_by(session)
    if existing is not None and existing.environment != env:
        raise EnvironmentMismatch(
            f"database belongs to {existing.environment!r}, this process is {env!r}"
        )
    return env


def describe(session: Session | None = None) -> dict:
    """Environment summary for /health, /status and every report artefact."""
    env = current()
    out: dict = {
        "environment": env,
        "is_production": env == PROD,
        "data_is_synthetic": env == DEV,
    }
    if session is not None:
        existing = claimed_by(session)
        out["database_claimed_by"] = existing.environment if existing else None
        out["database_claimed_at"] = (
            existing.claimed_at.isoformat() if existing else None
        )
        out["mismatch"] = bool(existing and existing.environment != env)
    if env == DEV:
        out["warning"] = (
            "DEV DEPLOYMENT. Amounts recorded here were typed in by a human, not "
            "observed from a real settlement. Nothing in this database is a financial "
            "record and no figure here may be filed, reported or relied on."
        )
    return out
