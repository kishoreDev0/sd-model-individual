from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

# Env must be set before app.config is imported anywhere.
os.environ.setdefault("PAN_A", "ABCDE1234F")
os.environ.setdefault("BANK_A", "HDFC0001234-000111222333")
os.environ.setdefault("PAN_B", "ZYXWV9876E")
os.environ.setdefault("BANK_B", "ICIC0005678-000444555666")
os.environ.setdefault("AGENT_SECRET_KEY", "1p9Zt6nXvQ0hWq3cLmS8bYd2Ef7GjKa4RuTiOoPlZxA=")

from app.config import load_config  # noqa: E402
from app.db import make_engine  # noqa: E402
from app.models.db_models import Base  # noqa: E402
from app.models.enums import LegalStatus, ResourceKind, SourceType, StrategyStatus  # noqa: E402
from app.models.strategy import LegalAssessment, Provenance, StrategySpec  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session", autouse=True)
def _valid_secret_key():
    """A real Fernet key, generated for tests only — never used in production."""
    from cryptography.fernet import Fernet

    try:
        Fernet(os.environ["AGENT_SECRET_KEY"].encode())
    except Exception:
        os.environ["AGENT_SECRET_KEY"] = Fernet.generate_key().decode()
    yield


@pytest.fixture(autouse=True)
def _isolate_writable_paths(tmp_path, monkeypatch):
    """Never let a test write into the repository's data/ directory.

    The kill switch writes tax reports and alert files, and the secrets store
    writes ciphertext. Both are redirected per-test.
    """
    monkeypatch.setenv("AGENT_KILLSWITCH_DIR", str(tmp_path / "killswitch"))
    monkeypatch.setenv("AGENT_SECRETS_PATH", str(tmp_path / "secrets.json"))
    yield


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    """No test may reach AWS.

    `config/agent.yaml` chains `ENV:PAN_A|SSM:/...`, so any test that unsets an
    env var would otherwise attempt a real Parameter Store call. Tests that
    exercise the SSM path substitute this factory themselves.
    """

    def blocked():
        raise RuntimeError("SSM access is blocked in tests; substitute _ssm_client")

    monkeypatch.setattr("app.secret_sources._ssm_client", blocked)
    yield


@pytest.fixture(autouse=True)
def _default_environment(monkeypatch):
    """Tests run as prod unless they say otherwise — the fail-safe default."""
    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")
    yield


@pytest.fixture()
def config(tmp_path, monkeypatch):
    """The real config file, with an empty manual store so no offers leak in."""
    store = tmp_path / "manual_offers.yaml"
    store.write_text(
        "version: 1\ncapital_yield_offers: []\ntime_labor_offers: []\n"
        "http_json_rate_sources: []\nupwork_api_queries: []\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(store))
    return load_config(REPO_ROOT / "config" / "agent.yaml")


@pytest.fixture()
def manual_store(tmp_path, monkeypatch):
    path = tmp_path / "offers.yaml"
    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(path))
    return path


@pytest.fixture()
def session(tmp_path) -> Session:
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def now() -> datetime:
    return datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------ spec factory --
def make_spec(
    *,
    key: str = "test:one",
    scanner: str = "capital_yield",
    kind: ResourceKind = ResourceKind.CAPITAL,
    capital: str = "5",
    hours: str = "0",
    expected: str = "1",
    stddev: str = "0",
    confidence: float = 0.9,
    person: str = "person_a",
    jurisdiction: str = "IN",
    horizon_days: int = 30,
    divisible: bool = False,
    legal_status: LegalStatus = LegalStatus.CLEAR,
    status: StrategyStatus = StrategyStatus.DISCOVERED,
    expires_in_days: int | None = 30,
    raw: dict | None = None,
) -> StrategySpec:
    """Synthetic fixture for solver/engine tests.

    This exists ONLY for tests. It is not importable from app/ and no runtime code
    path constructs specs from invented numbers.
    """
    observed = datetime.now(timezone.utc) - timedelta(hours=1)
    return StrategySpec(
        strategy_key=key,
        title=f"synthetic {key}",
        scanner=scanner,
        resource_kind=kind,
        capital_required_usd=Decimal(capital),
        time_required_hrs=Decimal(hours),
        expected_return_usd=Decimal(expected),
        return_stddev_usd=Decimal(stddev),
        horizon_days=horizon_days,
        confidence=confidence,
        person=person,
        jurisdiction=jurisdiction,
        provenance=Provenance(
            source_type=SourceType.MANUAL_ENTRY,
            source_ref="https://example.test/offer (synthetic test fixture)",
            observed_at=observed,
            observed_by=person,
        ),
        legal=LegalAssessment(status=legal_status, notes="test fixture"),
        status=status,
        divisible=divisible,
        expires_at=(
            observed + timedelta(days=expires_in_days) if expires_in_days is not None else None
        ),
        raw=raw or {},
    )
