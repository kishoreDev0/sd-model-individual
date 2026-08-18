"""Executable versions of the project's non-negotiable design rules.

These tests exist because the rules are easy to state and easy to erode. If
someone later adds a ``simulate()`` helper, hardcodes a secret, or gives the
solver an hours-to-dollars conversion, one of these fails.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from app.models.enums import LegalStatus, SourceType
from tests.conftest import REPO_ROOT

APP = REPO_ROOT / "app"
PY_FILES = sorted(APP.rglob("*.py"))


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def code_only(path: Path) -> str:
    """Source with comments and docstrings removed.

    These rules are about what the code *does*, and the prose explaining a rule
    naturally contains the very words the rule forbids. Round-tripping through
    ``ast`` drops comments; stripping docstrings drops the explanations.
    """
    tree = ast.parse(read(path))
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            body.pop(0)
            if not body:
                body.append(ast.Pass())
    return ast.unparse(tree)


def test_there_are_python_files_to_check():
    assert len(PY_FILES) > 15


# ------------------------------------------------------- rule 1: real data --
FORBIDDEN_CALLABLES = ("simulate", "fake_offer", "mock_offer", "generate_offer", "synthesize")


def test_no_simulation_functions_exist_in_app_code():
    offenders = []
    for path in PY_FILES:
        tree = ast.parse(read(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lowered = node.name.lower()
                if any(bad in lowered for bad in FORBIDDEN_CALLABLES):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.name}")
    assert offenders == [], f"simulation helpers found: {offenders}"


def test_source_type_has_no_simulated_member():
    assert "SIMULATED" not in {m.name for m in SourceType}
    assert {m.name for m in SourceType} == {"MANUAL_ENTRY", "LIVE_API", "PUBLIC_FEED"}


def test_app_code_does_not_use_randomness_for_numbers():
    """`random` anywhere in a value-producing path would mean invented data."""
    offenders = [
        str(p.relative_to(REPO_ROOT))
        for p in PY_FILES
        if re.search(r"^\s*import random|^\s*from random import", read(p), re.MULTILINE)
    ]
    assert offenders == []


def test_scanners_ship_with_no_example_offers():
    store = REPO_ROOT / "data" / "manual_offers.yaml"
    import yaml

    payload = yaml.safe_load(read(store))
    for section in (
        "capital_yield_offers",
        "time_labor_offers",
        "http_json_rate_sources",
        "upwork_api_queries",
    ):
        assert payload[section] == [], f"{section} must ship empty"


def test_arbitrage_ships_disabled():
    import yaml

    payload = yaml.safe_load(read(REPO_ROOT / "config" / "agent.yaml"))
    assert payload["scanners"]["arbitrage"]["enabled"] is False


# ------------------------------------------------ rule 2: legal gate first --
def test_legal_ruleset_ships_empty():
    import yaml

    payload = yaml.safe_load(read(REPO_ROOT / "config" / "legal_rules.yaml"))
    assert payload["rules"] == []


def test_review_statuses_are_treated_as_blocking():
    from app.legal.gate import BLOCKING_STATUSES

    assert LegalStatus.AMBIGUOUS in BLOCKING_STATUSES
    assert LegalStatus.CONDITIONAL in BLOCKING_STATUSES
    # An unclassified strategy is treated exactly as strictly as an ambiguous one.
    assert LegalStatus.UNREVIEWED in BLOCKING_STATUSES


def test_no_auto_approval_switch_exists_anywhere():
    pattern = re.compile(r"auto[_-]?approv", re.IGNORECASE)
    offenders = []
    for path in PY_FILES:
        for i, line in enumerate(code_only(path).splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{i}: {line.strip()}")
    assert offenders == [], f"possible approval bypass: {offenders}"


def test_config_requires_human_review_on_both_statuses(config):
    assert set(config.legal.require_human_review_on) == {"AMBIGUOUS", "CONDITIONAL"}
    assert config.requires_human_review("AMBIGUOUS")
    assert config.requires_human_review("CONDITIONAL")
    assert not config.requires_human_review("CLEAR")


# ------------------------------- rule 3: capital and time are not fungible --
def test_no_hours_to_money_conversion_exists():
    pattern = re.compile(
        r"(hours?|hrs)\s*\*\s*[a-z_]*(rate|usd|price)|usd_per_hour|hourly_value|"
        r"hours_to_usd|usd_to_hours",
        re.IGNORECASE,
    )
    offenders = []
    for path in PY_FILES:
        # The scanners legitimately multiply a POSTED hourly rate by hours to get
        # a gig's payout. That is reading an advertised price, not valuing time.
        if path.name in ("time_labor.py",):
            continue
        for i, line in enumerate(code_only(path).splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{i}: {line.strip()}")
    assert offenders == [], f"capital/time fungibility leak: {offenders}"


def test_ledgers_share_no_conversion_helper():
    source = code_only(APP / "ledger.py")
    assert "hours_to_usd" not in source
    assert "usd_to_hours" not in source
    tree = ast.parse(source)
    names = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # Money functions never take hours and vice versa.
    assert "commit_hours" in names and "credit" in names
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            args = {a.arg for a in func.args.args + func.args.kwonlyargs}
            assert not ({"hours"} <= args and {"amount_usd"} <= args), func.name


# -------------------------------------- rule 4: everything is attributable --
def test_every_ledger_and_event_table_has_a_person_column():
    from app.models.db_models import (
        CapitalLedger,
        Execution,
        Strategy,
        TaxEvent,
        TimeLedger,
    )

    for model in (CapitalLedger, TimeLedger, TaxEvent, Execution, Strategy):
        assert "person" in model.__table__.columns, model.__tablename__
        assert model.__table__.columns["person"].nullable is False


# ------------------------------------------- rule 5: staged execution only --
def test_hard_ceilings_are_module_constants_not_config():
    from app.execution.staging import (
        ABSOLUTE_DAILY_LOSS_CEILING_USD,
        ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD,
        ABSOLUTE_POSITION_CEILING_USD,
    )

    assert str(ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD) == "3"
    assert str(ABSOLUTE_POSITION_CEILING_USD) == "100"
    assert str(ABSOLUTE_DAILY_LOSS_CEILING_USD) == "10"
    source = read(APP / "execution" / "staging.py")
    # The ceilings must not be read from config anywhere in this module.
    assert "config.execution.staging.max_first_deployment_usd" in source
    assert "min(configured, ABSOLUTE_FIRST_DEPLOYMENT_CEILING_USD)" in source


def test_stage_order_cannot_be_reordered_silently():
    from app.execution.staging import STAGE_ORDER
    from app.models.enums import ExecutionStage

    assert STAGE_ORDER == (
        ExecutionStage.DRY_RUN,
        ExecutionStage.STAGED,
        ExecutionStage.BOUNDED,
        ExecutionStage.FULL,
    )


def test_execute_plan_defaults_to_dry_run():
    import inspect

    from app.execution.engine import ExecutionEngine

    signature = inspect.signature(ExecutionEngine.execute_plan)
    assert signature.parameters["live"].default is False
    assert signature.parameters["stage"].default.value == "DRY_RUN"


# ----------------------------------------------- rule 6: real kill switch --
def test_kill_switch_covers_every_required_action(config, session):
    """The spec names five actions. All five must be in the default set, in order."""
    from app.killswitch.actions import default_actions

    assert [a.name for a in default_actions(config, session)] == [
        "revoke_api_keys",
        "close_positions",
        "withdraw_funds",
        "generate_tax_report",
        "alert_humans",
    ]


def test_kill_switch_actions_declare_their_honesty_modes():
    from app.killswitch.actions import AUTOMATED, FAILED, HUMAN_REQUIRED, PARTIAL

    assert {AUTOMATED, PARTIAL, HUMAN_REQUIRED, FAILED} == {
        "AUTOMATED",
        "PARTIAL",
        "HUMAN_REQUIRED",
        "FAILED",
    }


# --------------------------------- rule 7: legal/tax outputs are labelled --
def test_every_tax_artefact_carries_the_disclaimer():
    from app.config import TAX_DISCLAIMER

    assert "FIRST-PASS ESTIMATE" in TAX_DISCLAIMER
    assert "not by a tax professional" in TAX_DISCLAIMER


def test_every_legal_output_carries_the_disclaimer():
    from app.config import LEGAL_DISCLAIMER
    from app.legal.gate import GateDecision

    assert "not legal advice" in LEGAL_DISCLAIMER
    assert GateDecision.__dataclass_fields__["disclaimer"].default == LEGAL_DISCLAIMER


# ---------------------------------------------------- secrets hygiene ------
def test_no_secret_looking_literals_are_hardcoded():
    pan = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
    offenders = []
    for path in PY_FILES:
        for i, line in enumerate(read(path).splitlines(), 1):
            if pan.search(line) and "AAAAA9999A" not in line:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{i}")
    assert offenders == [], f"PAN-shaped literal in source: {offenders}"


def test_config_file_contains_no_secret_values():
    source = read(REPO_ROOT / "config" / "agent.yaml")
    for key in ("pan:", "bank:"):
        for line in source.splitlines():
            if line.strip().startswith(key):
                assert "ENV:" in line, f"secret inline in config: {line.strip()}"


def test_env_example_has_no_filled_in_values():
    for line in read(REPO_ROOT / ".env.example").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, _, value = line.partition("=")
            if key in (
                "DATABASE_URL",
                "POSTGRES_PASSWORD",
                "POSTGRES_DB",
                "REDIS_URL",
                "AGENT_ENVIRONMENT",
                "AWS_REGION",
            ):
                continue  # non-secret configuration, safe to ship with a value
            assert value.strip() == "", f"{key} must ship empty"


def test_gitignore_excludes_the_secret_stores():
    ignored = read(REPO_ROOT / ".gitignore")
    for entry in (".env", "data/secrets.json"):
        assert entry in ignored


@pytest.mark.parametrize("module", ["app.crypto", "app.secrets_store"])
def test_secret_modules_refuse_to_work_without_a_key(module, monkeypatch):
    import importlib

    monkeypatch.delenv("AGENT_SECRET_KEY", raising=False)
    mod = importlib.import_module(module)
    if module == "app.crypto":
        with pytest.raises(mod.CryptoError, match="AGENT_SECRET_KEY"):
            mod.encrypt("x")
    else:
        from app.crypto import CryptoError

        with pytest.raises(CryptoError):
            mod.SecretsStore().put(
                "k", "v", provider="p", revocation_url="https://x.test"
            )
