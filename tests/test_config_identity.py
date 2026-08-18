"""Phase 0.1 — identity, secret handling and config loading."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from app.config import ConfigError, load_config
from app.crypto import decrypt, encrypt, last4, redact
from app.models.identity import IdentityMap, PersonIdentity
from tests.conftest import REPO_ROOT


def test_env_references_are_resolved(config):
    person = config.identity.get("person_a")
    assert person.pan is not None
    assert person.pan.get_secret_value() == "ABCDE1234F"
    assert config.is_ready_for_execution()


def test_missing_env_leaves_field_unset_and_blocks_execution(monkeypatch):
    monkeypatch.delenv("PAN_A", raising=False)
    config = load_config(REPO_ROOT / "config" / "agent.yaml")
    # The whole reference chain is recorded, so the operator can see that both
    # the env var and the SSM fallback were tried.
    assert any("PAN_A" in ref for ref in config.missing_secrets)
    assert config.identity.get("person_a").pan is None
    assert not config.is_ready_for_execution()
    with pytest.raises(ConfigError, match="PAN_A"):
        config.assert_ready_for_execution()


def test_secrets_never_appear_in_repr_or_public_dict(config):
    person = config.identity.get("person_a")
    assert "ABCDE1234F" not in repr(person)
    public = person.public_dict()
    assert public["pan_last4"] == "234F"
    assert "ABCDE1234F" not in str(public)
    assert "ABCDE1234F" not in str(config.public_dict())


def test_pan_format_is_validated_for_india():
    with pytest.raises(ValidationError, match="AAAAA9999A"):
        PersonIdentity(name="person_x", jurisdiction="IN", pan=SecretStr("nope"))


def test_person_key_must_be_snake_case():
    with pytest.raises(ValidationError, match="snake_case"):
        PersonIdentity(name="Person A", jurisdiction="IN")


def test_identity_lookup_is_strict(config):
    with pytest.raises(KeyError, match="unknown person"):
        config.identity.get("nobody")


def test_identity_map_rejects_duplicates():
    p = PersonIdentity(name="person_a", jurisdiction="IN")
    with pytest.raises(ValidationError, match="duplicate"):
        IdentityMap(people=(p, p))


def test_deactivated_person_cannot_act():
    people = (
        PersonIdentity(name="person_a", jurisdiction="IN", active=False),
    )
    with pytest.raises(ValueError, match="deactivated"):
        IdentityMap(people=people).require_active("person_a")


def test_time_pool_is_separate_from_capital(config):
    assert config.time_pool.weekly_hrs == Decimal("20")
    assert sum(config.time_pool.per_person_hrs.values()) == Decimal("20")
    # There is no field, method or conversion linking the two pools.
    assert not hasattr(config.capital_pool, "hours")
    assert not hasattr(config.time_pool, "usd")


def test_round_trip_encryption_and_redaction():
    token = encrypt("ABCDE1234F")
    assert token != "ABCDE1234F"
    assert decrypt(token) == "ABCDE1234F"
    assert last4("ABCDE1234F") == "234F"
    assert redact("ABCDE1234F") == "****234F"
    assert redact(None) == "<unset>"


def test_config_rejects_overcommitted_hours(tmp_path):
    src = (REPO_ROOT / "config" / "agent.yaml").read_text(encoding="utf-8")
    broken = src.replace("weekly_hrs: 20", "weekly_hrs: 5", 1)
    path = tmp_path / "bad.yaml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ConfigError, match="exceeds time_pool.weekly_hrs"):
        load_config(path)
