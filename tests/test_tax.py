"""Tax estimation — must never present itself as final or authoritative."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import TAX_DISCLAIMER
from app.ledger import TAX_RESERVE, CapitalLedgerRepo
from app.tax.estimator import TaxEstimator, build_tax_report


def test_rate_is_never_guessed(config, session):
    estimator = TaxEstimator(config, session)
    with pytest.raises(ValueError, match="no tax rate configured"):
        estimator.record_event(
            person="person_a",
            jurisdiction="FR",
            gross_usd=Decimal("10"),
            event_type="x",
        )


def test_event_must_name_a_known_person(config, session):
    estimator = TaxEstimator(config, session)
    with pytest.raises(KeyError, match="unknown person"):
        estimator.record_event(
            person="ghost", jurisdiction="IN", gross_usd=Decimal("10"), event_type="x"
        )


def test_event_carries_its_basis_and_estimate_flag(config, session):
    event = TaxEstimator(config, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("10"), event_type="gig"
    )
    session.commit()
    assert event.estimated_rate_pct == Decimal("30.000")
    assert event.estimated_tax_usd == Decimal("3.0000")
    assert event.is_estimate is True
    assert event.reviewed_by_professional is False
    assert "config tax.default_rate_pct_by_jurisdiction[IN]" in event.rate_basis
    assert TAX_DISCLAIMER in event.rate_basis


def test_report_is_stamped_unreviewed_by_default(config, session):
    TaxEstimator(config, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("10"), event_type="gig"
    )
    session.commit()
    report = build_tax_report(config, session)
    assert report["STATUS"] == "UNREVIEWED — DO NOT FILE"
    assert report["reviewed_by_professional"] is False
    assert "No slabs, deductions" in report["methodology"]
    assert report["next_steps_for_the_human"]


def test_report_marked_reviewed_only_when_config_says_so(config, session):
    reviewed = config.model_copy(
        update={"tax": config.tax.model_copy(update={"reviewed_by_professional": True})}
    )
    TaxEstimator(reviewed, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("10"), event_type="gig"
    )
    session.commit()
    assert build_tax_report(reviewed, session)["STATUS"] == "REVIEWED"


def test_report_flags_an_insufficient_reserve(config, session):
    ledger = CapitalLedgerRepo(session)
    ledger.credit(
        person="person_a", amount_usd=Decimal("1"), reason="reserve", bucket=TAX_RESERVE
    )
    TaxEstimator(config, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("20"), event_type="gig"
    )
    session.commit()
    totals = build_tax_report(config, session)["totals"]
    assert totals["estimated_tax_usd"] == "6.0000"
    assert totals["tax_reserve_held_usd"] == "1.0000"
    assert totals["reserve_shortfall_usd"] == "5.0000"
    assert totals["reserve_is_sufficient"] is False


def test_report_confirms_a_sufficient_reserve(config, session):
    ledger = CapitalLedgerRepo(session)
    ledger.credit(
        person="person_a", amount_usd=Decimal("10"), reason="reserve", bucket=TAX_RESERVE
    )
    TaxEstimator(config, session).record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("20"), event_type="gig"
    )
    session.commit()
    assert build_tax_report(config, session)["totals"]["reserve_is_sufficient"] is True


def test_report_is_per_person_and_shows_only_last4(config, session):
    estimator = TaxEstimator(config, session)
    estimator.record_event(
        person="person_a", jurisdiction="IN", gross_usd=Decimal("10"), event_type="gig"
    )
    estimator.record_event(
        person="person_b", jurisdiction="IN", gross_usd=Decimal("4"), event_type="gig"
    )
    session.commit()
    report = build_tax_report(config, session)
    people = {p["person"]: p for p in report["by_person"]}
    assert set(people) == {"person_a", "person_b"}
    assert people["person_b"]["estimated_tax_usd"] == "1.2000"
    assert people["person_a"]["identity"]["pan_last4"] == "234F"
    assert "ABCDE1234F" not in str(report)
    assert "ZYXWV9876E" not in str(report)


def test_empty_report_still_carries_the_disclaimer(config, session):
    report = build_tax_report(config, session)
    assert report["events"] == []
    assert report["totals"]["estimated_tax_usd"] == "0.0000"
    assert "FIRST-PASS ESTIMATE" in report["DISCLAIMER"]
