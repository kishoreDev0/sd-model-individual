"""Phases 1 & 2 — scanners must produce nothing rather than invent anything."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import yaml

from app.scanners.arbitrage import ArbitrageScanner
from app.scanners.capital_yield import CapitalYieldScanner
from app.scanners.manual_entry import ManualEntryError, append_record, validate_common
from app.scanners.time_labor import TimeLaborScanner

OBSERVED = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()


def write(path, section, records):
    path.write_text(
        yaml.safe_dump({"version": 1, section: records}, sort_keys=False), encoding="utf-8"
    )


# ------------------------------------------------------------- empty state --
def test_capital_scanner_finds_nothing_without_manual_records(config, manual_store):
    result = CapitalYieldScanner(config).scan()
    assert result.ran
    assert result.specs == []
    assert any("will not fabricate" in w for w in result.warnings)


def test_time_scanner_warns_that_fiverr_has_no_adapter(config, manual_store):
    result = TimeLaborScanner(config).scan()
    assert any("fiverr" in w and "no adapter exists" in w for w in result.warnings)
    assert result.specs == []


def test_arbitrage_is_disabled_and_has_no_data_source(config):
    scanner = ArbitrageScanner(config, deployable_capital_usd=Decimal("7"))
    result = scanner.scan()
    assert not result.ran
    assert "disabled in config" in result.disabled_reason


def test_arbitrage_stays_off_even_if_enabled_below_capital_floor(config, monkeypatch):
    settings = config.scanners["arbitrage"].model_copy(update={"enabled": True})
    scanner = ArbitrageScanner(config, deployable_capital_usd=Decimal("7"))
    scanner.settings = settings
    assert "requires deployable capital > 50" in scanner.preflight()


def test_arbitrage_without_measured_capital_refuses(config):
    settings = config.scanners["arbitrage"].model_copy(update={"enabled": True})
    scanner = ArbitrageScanner(config, deployable_capital_usd=None)
    scanner.settings = settings
    assert "measured deployable-capital figure" in scanner.preflight()


# -------------------------------------------------------- manual validation --
def test_manual_entry_requires_provenance():
    with pytest.raises(ManualEntryError, match="missing required field"):
        validate_common({"title": "x", "confidence": 0.5})


def test_manual_entry_rejects_naive_timestamp():
    with pytest.raises(ManualEntryError, match="timezone offset"):
        validate_common(
            {
                "id": "a",
                "title": "x",
                "jurisdiction": "IN",
                "person": "person_a",
                "observed_by": "person_a",
                "source_url": "https://x.test",
                "observed_at": "2026-01-01T00:00:00",
                "confidence": 0.5,
            }
        )


def test_manual_entry_rejects_future_observation():
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with pytest.raises(ManualEntryError, match="not an observation"):
        validate_common(
            {
                "id": "a",
                "title": "x",
                "jurisdiction": "IN",
                "person": "person_a",
                "observed_by": "person_a",
                "source_url": "https://x.test",
                "observed_at": future,
                "confidence": 0.5,
            }
        )


def test_manual_entry_requires_explicit_confidence():
    with pytest.raises(ManualEntryError, match="confidence is required"):
        validate_common(
            {
                "id": "a",
                "title": "x",
                "jurisdiction": "IN",
                "person": "person_a",
                "observed_by": "person_a",
                "source_url": "https://x.test",
                "observed_at": OBSERVED,
            }
        )


def test_append_record_validates_before_writing(manual_store):
    with pytest.raises(ManualEntryError):
        append_record("capital_yield_offers", {"title": "incomplete"})
    assert not manual_store.exists()


# ------------------------------------------------------------ capital yield --
def _bonus(**over):
    base = {
        "id": "bonus1",
        "title": "Bank X signup bonus",
        "kind": "BANK_BONUS",
        "provider": "Bank X",
        "jurisdiction": "IN",
        "person": "person_a",
        "capital_required_usd": 5,
        "payout_usd": 1.5,
        "horizon_days": 30,
        "confidence": 0.9,
        "observed_at": OBSERVED,
        "observed_by": "person_a",
        "source_url": "https://bankx.test/offer",
    }
    base.update(over)
    return base


def test_bank_bonus_becomes_a_capital_strategy(config, manual_store):
    write(manual_store, "capital_yield_offers", [_bonus()])
    result = CapitalYieldScanner(config).scan()
    assert len(result.specs) == 1
    spec = result.specs[0]
    assert spec.capital_required_usd == Decimal("5")
    assert spec.time_required_hrs == Decimal("0")
    assert spec.expected_return_usd == Decimal("1.5")
    assert spec.divisible is False
    assert spec.provenance.source_type.value == "MANUAL_ENTRY"
    assert "bankx.test" in spec.provenance.source_ref


def test_apy_offer_is_prorated_not_annualised(config, manual_store):
    write(
        manual_store,
        "capital_yield_offers",
        [_bonus(id="fd1", kind="FD", payout_usd=None, apy_pct=7.3, horizon_days=365)],
    )
    result = CapitalYieldScanner(config).scan()
    spec = result.specs[0]
    assert spec.expected_return_usd == Decimal("0.3650")
    assert "no compounding assumed" in spec.raw["return_basis"]


def test_offer_needs_a_stated_return(config, manual_store):
    write(manual_store, "capital_yield_offers", [_bonus(payout_usd=None)])
    result = CapitalYieldScanner(config).scan()
    assert result.specs == []
    assert "state either payout_usd" in result.rejected[0]["reason"]


def test_variable_rate_offer_must_state_its_spread(config, manual_store):
    write(
        manual_store,
        "capital_yield_offers",
        [_bonus(id="stake1", kind="STAKING", payout_usd=None, apy_pct=4.0)],
    )
    result = CapitalYieldScanner(config).scan()
    assert result.specs == []
    assert "return_stddev_usd is required" in result.rejected[0]["reason"]


def test_low_confidence_offer_is_dropped(config, manual_store):
    write(manual_store, "capital_yield_offers", [_bonus(confidence=0.2)])
    result = CapitalYieldScanner(config).scan()
    assert result.specs == []
    assert "below min_confidence 0.7" in result.rejected[0]["reason"]


def test_offer_for_unknown_person_is_dropped(config, manual_store):
    write(manual_store, "capital_yield_offers", [_bonus(person="person_z")])
    result = CapitalYieldScanner(config).scan()
    assert result.specs == []
    assert "unknown person" in result.rejected[0]["reason"]


def test_expired_offer_is_dropped(config, manual_store):
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    write(
        manual_store,
        "capital_yield_offers",
        [_bonus(observed_at=old, expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())],
    )
    result = CapitalYieldScanner(config).scan()
    assert result.specs == []
    assert "expired" in result.rejected[0]["reason"]


def test_indivisible_bonus_cannot_be_marked_divisible(config, manual_store):
    write(manual_store, "capital_yield_offers", [_bonus(divisible=True)])
    result = CapitalYieldScanner(config).scan()
    assert "cannot be marked divisible" in result.rejected[0]["reason"]


def test_http_json_rate_reports_nothing_when_unconfigured(config, manual_store):
    write(manual_store, "capital_yield_offers", [])
    scanner = CapitalYieldScanner(config)
    scanner.settings = config.scanners["capital_yield"].model_copy(
        update={"sources": ("MANUAL_ENTRY", "HTTP_JSON_RATE")}
    )
    result = scanner.scan()
    assert any("no endpoint is configured" in w for w in result.warnings)
    assert result.specs == []


# ------------------------------------------------------------- time labour --
def _gig(**over):
    base = {
        "id": "gig1",
        "title": "Clean a CSV export",
        "platform": "upwork",
        "jurisdiction": "IN",
        "person": "person_a",
        "time_required_hrs": 4,
        "hourly_rate_usd": 20,
        "platform_fee_pct": 10,
        "return_stddev_usd": 20,
        "horizon_days": 7,
        "confidence": 0.5,
        "observed_at": OBSERVED,
        "observed_by": "person_a",
        "source_url": "https://www.upwork.com/jobs/~012345",
        "skills_required": ["python"],
    }
    base.update(over)
    return base


def test_gig_becomes_a_time_strategy_net_of_fees(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig()])
    result = TimeLaborScanner(config).scan()
    assert len(result.specs) == 1
    spec = result.specs[0]
    assert spec.time_required_hrs == Decimal("4")
    assert spec.capital_required_usd == Decimal("0")
    assert spec.expected_return_usd == Decimal("72.0000")  # 80 gross - 10%
    assert spec.raw["proposal_must_be_human_submitted"] is True


def test_gig_may_not_consume_capital(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig(capital_required_usd=5)])
    result = TimeLaborScanner(config).scan()
    assert result.specs == []
    assert "separate resources" in result.rejected[0]["reason"]


def test_platform_fee_must_be_stated(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig(platform_fee_pct=None)])
    result = TimeLaborScanner(config).scan()
    assert "platform_fee_pct is required" in result.rejected[0]["reason"]


def test_gig_stddev_must_be_stated(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig(return_stddev_usd=None)])
    result = TimeLaborScanner(config).scan()
    assert "return_stddev_usd is required" in result.rejected[0]["reason"]


def test_undeclared_skill_is_refused(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig(skills_required=["rust"])])
    result = TimeLaborScanner(config).scan()
    assert "no declared skill" in result.rejected[0]["reason"]


def test_rate_below_declared_floor_is_refused(config, manual_store):
    write(manual_store, "time_labor_offers", [_gig(hourly_rate_usd=5)])
    result = TimeLaborScanner(config).scan()
    assert "below" in result.rejected[0]["reason"]
    assert "floor" in result.rejected[0]["reason"]


def test_upwork_api_source_refuses_without_token(config, manual_store, monkeypatch):
    monkeypatch.delenv("UPWORK_API_TOKEN", raising=False)
    write(manual_store, "time_labor_offers", [])
    scanner = TimeLaborScanner(config)
    scanner.settings = config.scanners["time_labor"].model_copy(
        update={"sources": ("MANUAL_ENTRY", "UPWORK_API")}
    )
    result = scanner.scan()
    assert any("UPWORK_API_TOKEN is unset" in w for w in result.warnings)
    assert any("Scraping Upwork is prohibited" in w for w in result.warnings)
    assert result.specs == []
