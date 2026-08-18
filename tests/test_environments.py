"""dev / prod separation, and secret resolution via ENV and SSM."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app import environment
from app.config import load_config
from app.environment import EnvironmentMismatch
from app.secret_sources import is_reference, reset_cache, resolve
from tests.conftest import REPO_ROOT

DEV_CONFIG = REPO_ROOT / "config" / "agent.dev.yaml"
PROD_CONFIG = REPO_ROOT / "config" / "agent.yaml"


@pytest.fixture(autouse=True)
def _clear_ssm_cache():
    reset_cache()
    yield
    reset_cache()


# ------------------------------------------------------------- environment --
def test_defaults_to_prod_when_unset(monkeypatch):
    monkeypatch.delenv("AGENT_ENVIRONMENT", raising=False)
    assert environment.current() == "prod"
    assert environment.is_prod()
    assert not environment.is_dev()


def test_dev_is_opt_in(monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    assert environment.is_dev()


def test_an_unknown_environment_is_refused(monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "staging")
    with pytest.raises(EnvironmentMismatch, match="not one of"):
        environment.current()


def test_first_process_claims_the_database(session, monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    row = environment.claim(session, claimed_by_whom="tester")
    assert row.environment == "dev"
    # Claiming again under the same environment is a no-op, not an error.
    assert environment.claim(session).id == row.id


def test_a_prod_process_is_refused_on_a_dev_database(session, monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    environment.claim(session, claimed_by_whom="dev-box")

    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")
    with pytest.raises(EnvironmentMismatch, match="claimed by the 'dev' deployment"):
        environment.claim(session)
    with pytest.raises(EnvironmentMismatch, match="database belongs to 'dev'"):
        environment.assert_matches(session)


def test_a_dev_process_is_refused_on_a_prod_database(session, monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")
    environment.claim(session, claimed_by_whom="prod-task")

    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    with pytest.raises(EnvironmentMismatch, match="claimed by the 'prod' deployment"):
        environment.claim(session)


def test_dev_describe_carries_a_synthetic_data_warning(session, monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    described = environment.describe(session)
    assert described["data_is_synthetic"] is True
    assert described["is_production"] is False
    assert "Nothing in this database is a financial record" in described["warning"]


def test_prod_describe_has_no_synthetic_warning(session, monkeypatch):
    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")
    described = environment.describe(session)
    assert described["data_is_synthetic"] is False
    assert "warning" not in described


# --------------------------------------------------- guards on the hot path --
def test_live_execution_is_refused_across_environments(config, session, monkeypatch):
    """The engine refuses before writing a row if the database is the wrong one."""
    from app.execution.engine import ExecutionEngine
    from app.ledger import CapitalLedgerRepo
    from app.legal.gate import LegalGate
    from app.models.enums import ExecutionStage
    from tests.conftest import make_spec
    from tests.test_execution import grant_dry_run_history, plan_for

    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    environment.claim(session, claimed_by_whom="dev")
    ledger = CapitalLedgerRepo(session)
    ledger.credit(person="person_a", amount_usd=Decimal("7"), reason="seed")
    session.commit()
    grant_dry_run_history(session)

    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")
    spec = make_spec()
    engine = ExecutionEngine(config, session, legal_gate=LegalGate(config))
    with pytest.raises(EnvironmentMismatch):
        engine.execute_plan(
            plan_for(spec, capital="2"),
            {spec.strategy_key: spec},
            live=True,
            stage=ExecutionStage.STAGED,
        )


def test_a_cycle_is_refused_across_environments(config, session, monkeypatch):
    from app.legal.corpus import LegalCorpus
    from app.legal.gate import LegalGate
    from app.orchestrator import Orchestrator

    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    environment.claim(session, claimed_by_whom="dev")
    monkeypatch.setenv("AGENT_ENVIRONMENT", "prod")

    orch = Orchestrator(config, session, legal_gate=LegalGate(config, LegalCorpus(session)))
    with pytest.raises(EnvironmentMismatch):
        orch.run_cycle()


def test_dev_tax_report_is_stamped_synthetic(config, session, monkeypatch):
    from app.tax.estimator import TaxEstimator, build_tax_report

    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    TaxEstimator(config, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("10"), event_type="gig"
    )
    session.commit()
    report = build_tax_report(config, session)
    assert report["STATUS"] == "DEV — SYNTHETIC DATA, NOT A TAX RECORD"
    assert report["deployment"]["data_is_synthetic"] is True


def test_a_reviewed_flag_cannot_make_a_dev_report_look_real(config, session, monkeypatch):
    from app.tax.estimator import build_tax_report

    monkeypatch.setenv("AGENT_ENVIRONMENT", "dev")
    reviewed = config.model_copy(
        update={"tax": config.tax.model_copy(update={"reviewed_by_professional": True})}
    )
    assert build_tax_report(reviewed, session)["STATUS"].startswith("DEV")


def test_the_live_confirmation_phrase_differs_per_environment():
    from app.cli import CONFIRM_PHRASE_BY_ENV

    assert CONFIRM_PHRASE_BY_ENV["dev"] != CONFIRM_PHRASE_BY_ENV["prod"]
    assert "REAL MONEY" in CONFIRM_PHRASE_BY_ENV["prod"]
    assert "NO REAL MONEY" in CONFIRM_PHRASE_BY_ENV["dev"]


# ------------------------------------------------------------ dev config ----
def test_dev_config_loads_with_the_fake_identity_values(monkeypatch, tmp_path):
    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(tmp_path / "m.yaml"))
    monkeypatch.setenv("PAN_A", "AAAPZ1234C")
    monkeypatch.setenv("BANK_A", "DEVBANK0000-000000000001")
    monkeypatch.setenv("PAN_B", "AAAPZ5678D")
    monkeypatch.setenv("BANK_B", "DEVBANK0000-000000000002")
    config = load_config(DEV_CONFIG)
    assert config.is_ready_for_execution()
    assert config.agent.no_viable_strategy_weeks == 1
    assert config.orchestrator.mandatory_approval_weeks == 0


def test_dev_config_does_not_reach_for_production_parameters():
    """A dev process must never read a prod SSM path."""
    import yaml

    payload = yaml.safe_load(DEV_CONFIG.read_text(encoding="utf-8"))
    for persona in payload["capital_pool"]["personas"]:
        for field in ("pan", "bank"):
            assert "SSM:" not in persona[field], persona[field]


def test_dev_config_cannot_relax_the_hard_caps(monkeypatch, tmp_path, session):
    from app.execution.staging import ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD, StageGuard

    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(tmp_path / "m.yaml"))
    monkeypatch.setenv("PAN_A", "AAAPZ1234C")
    monkeypatch.setenv("BANK_A", "x1")
    monkeypatch.setenv("PAN_B", "AAAPZ5678D")
    monkeypatch.setenv("BANK_B", "x2")
    config = load_config(DEV_CONFIG)
    guard = StageGuard(config, session)
    assert guard.first_deployment_cap() == ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD
    assert guard.position_cap() == Decimal("100")


def test_arbitrage_is_off_in_dev_too():
    import yaml

    payload = yaml.safe_load(DEV_CONFIG.read_text(encoding="utf-8"))
    assert payload["scanners"]["arbitrage"]["enabled"] is False


# -------------------------------------------------------- secret resolution --
def test_reference_detection():
    assert is_reference("ENV:FOO")
    assert is_reference("SSM:/a/b")
    assert is_reference("ENV:FOO|SSM:/a/b")
    assert not is_reference("plain-value")
    assert not is_reference(42)


def test_env_source_wins_when_set(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "from-env")
    result = resolve("ENV:MY_SECRET|SSM:/never/read")
    assert result.value == "from-env"
    assert result.source == "ENV:MY_SECRET"
    assert result.attempts == []


def test_audit_never_contains_the_value(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "super-secret")
    audit = resolve("ENV:MY_SECRET").audit()
    assert "super-secret" not in str(audit)
    assert audit["resolved"] is True
    assert audit["source"] == "ENV:MY_SECRET"


def test_an_empty_env_var_is_not_a_value(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "")
    result = resolve("ENV:MY_SECRET")
    assert not result.ok
    assert "set but empty" in result.attempts[0]


def test_chain_falls_through_to_ssm(monkeypatch):
    monkeypatch.delenv("MY_SECRET", raising=False)
    calls = []

    class FakeSSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803 - boto3 signature
            calls.append({"Name": Name, "WithDecryption": WithDecryption})
            return {"Parameter": {"Value": "from-ssm"}}

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: FakeSSM())
    result = resolve("ENV:MY_SECRET|SSM:/income-agent/prod/person_a/pan")
    assert result.value == "from-ssm"
    assert result.source == "SSM:/income-agent/prod/person_a/pan"
    assert calls == [
        {"Name": "/income-agent/prod/person_a/pan", "WithDecryption": True}
    ], "parameters must be fetched decrypted, by exact name"
    assert "ENV:MY_SECRET is not set" in result.attempts[0]


def test_ssm_failure_is_reported_not_raised(monkeypatch):
    monkeypatch.delenv("MY_SECRET", raising=False)

    class BrokenSSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            raise RuntimeError("AccessDeniedException")

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: BrokenSSM())
    result = resolve("ENV:MY_SECRET|SSM:/denied")
    assert not result.ok
    assert any("lookup failed" in a for a in result.attempts)


def test_ssm_error_message_carries_no_parameter_value(monkeypatch):
    monkeypatch.delenv("MY_SECRET", raising=False)

    class LeakySSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            raise RuntimeError("value was ABCDE1234F")

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: LeakySSM())
    result = resolve("SSM:/leaky")
    assert "ABCDE1234F" not in str(result.attempts)


def test_missing_boto3_is_reported_cleanly(monkeypatch):
    monkeypatch.delenv("MY_SECRET", raising=False)

    def no_boto3():
        raise ImportError("No module named 'boto3'")

    monkeypatch.setattr("app.secret_sources._ssm_client", no_boto3)
    result = resolve("SSM:/a/b")
    assert not result.ok
    assert "boto3 is not installed" in result.attempts[0]


def test_an_unrecognised_source_is_rejected():
    result = resolve("VAULT:/a/b")
    assert not result.ok
    assert "not a recognised source" in result.attempts[0]


def test_prod_config_falls_through_to_ssm_when_env_is_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(tmp_path / "m.yaml"))
    for name in ("PAN_A", "BANK_A", "PAN_B", "BANK_B"):
        monkeypatch.delenv(name, raising=False)

    values = {
        "/income-agent/prod/person_a/pan": "AAAPZ1234C",
        "/income-agent/prod/person_a/bank": "HDFC-0001",
        "/income-agent/prod/person_b/pan": "AAAPZ5678D",
        "/income-agent/prod/person_b/bank": "ICIC-0002",
    }

    class FakeSSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            return {"Parameter": {"Value": values[Name]}}

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: FakeSSM())
    config = load_config(PROD_CONFIG)
    assert config.missing_secrets == ()
    assert config.is_ready_for_execution()
    assert config.identity.get("person_a").pan.get_secret_value() == "AAAPZ1234C"
    sources = {entry["source"] for entry in config.secret_audit}
    assert all(s.startswith("SSM:") for s in sources)


def test_unresolvable_secrets_block_execution_with_a_useful_message(monkeypatch, tmp_path):
    from app.config import ConfigError

    monkeypatch.setenv("MANUAL_OFFERS_PATH", str(tmp_path / "m.yaml"))
    for name in ("PAN_A", "BANK_A", "PAN_B", "BANK_B"):
        monkeypatch.delenv(name, raising=False)

    class BrokenSSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            raise RuntimeError("ParameterNotFound")

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: BrokenSSM())
    config = load_config(PROD_CONFIG)
    assert not config.is_ready_for_execution()
    with pytest.raises(ConfigError) as exc:
        config.assert_ready_for_execution()
    message = str(exc.value)
    assert "did not resolve" in message
    assert "ENV:PAN_A is not set" in message
    assert "SSM:/income-agent/prod/person_a/pan lookup failed" in message


def test_encryption_key_can_come_from_ssm(monkeypatch):
    from cryptography.fernet import Fernet

    from app import crypto

    key = Fernet.generate_key().decode()
    monkeypatch.delenv("AGENT_SECRET_KEY", raising=False)
    monkeypatch.setenv("AGENT_SECRET_KEY_SSM_PARAM", "/income-agent/prod/fernet_key")

    class FakeSSM:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            assert Name == "/income-agent/prod/fernet_key"
            return {"Parameter": {"Value": key}}

    monkeypatch.setattr("app.secret_sources._ssm_client", lambda: FakeSSM())
    assert crypto.decrypt(crypto.encrypt("secret-value")) == "secret-value"


def test_no_key_anywhere_is_a_clear_error(monkeypatch):
    from app import crypto

    monkeypatch.delenv("AGENT_SECRET_KEY", raising=False)
    monkeypatch.delenv("AGENT_SECRET_KEY_SSM_PARAM", raising=False)
    with pytest.raises(crypto.CryptoError, match="no encryption key available"):
        crypto.encrypt("x")
