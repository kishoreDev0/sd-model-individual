"""Phase 0.1 — the legal gate must be fail-closed."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.legal.corpus import LegalCorpus
from app.legal.gate import LegalGate, load_ruleset
from app.models.enums import LegalStatus
from tests.conftest import REPO_ROOT, make_spec

SHIPPED_RULES = REPO_ROOT / "config" / "legal_rules.yaml"


def test_shipped_ruleset_is_empty_by_design():
    loaded = load_ruleset(SHIPPED_RULES)
    assert loaded.rules == []
    assert loaded.problems == []


def test_no_rule_means_unreviewed_and_blocked(config):
    gate = LegalGate(config, ruleset_path=SHIPPED_RULES)
    decision = gate.decide(make_spec(legal_status=LegalStatus.UNREVIEWED))
    assert decision.status is LegalStatus.UNREVIEWED
    assert decision.requires_human_review
    assert not decision.allowed_without_human


def test_missing_ruleset_file_still_blocks(config, tmp_path):
    gate = LegalGate(config, ruleset_path=tmp_path / "nope.yaml")
    assert gate.problems
    decision = gate.decide(make_spec())
    assert not decision.allowed_without_human


def test_unknown_jurisdiction_is_prohibited(config):
    gate = LegalGate(config, ruleset_path=SHIPPED_RULES)
    decision = gate.decide(make_spec(jurisdiction="DE"))
    assert decision.status is LegalStatus.PROHIBITED
    assert decision.hard_blocked
    assert not decision.requires_human_review  # nobody can approve it


def _write_rules(tmp_path, body: str):
    path = tmp_path / "rules.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_clear_rule_without_reviewer_is_downgraded(config, tmp_path):
    path = _write_rules(
        tmp_path,
        """
version: 1
rules:
  - id: r1
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CLEAR
    citations: ["Some Act s.1"]
    notes: n
""",
    )
    gate = LegalGate(config, ruleset_path=path)
    assert any("reviewed_by" in p for p in gate.problems)
    assert gate.evaluate(make_spec()).status is LegalStatus.AMBIGUOUS


def test_clear_rule_with_unresolvable_citation_is_downgraded(config, tmp_path, session):
    path = _write_rules(
        tmp_path,
        """
version: 1
rules:
  - id: r1
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CLEAR
    citations: ["Nonexistent Act s.99"]
    notes: n
    reviewed_by: "A Lawyer"
    reviewed_at: "2026-01-01T00:00:00+05:30"
""",
    )
    gate = LegalGate(config, LegalCorpus(session), ruleset_path=path)
    assessment = gate.evaluate(make_spec())
    assert assessment.status is LegalStatus.AMBIGUOUS
    assert "not present in the ingested legal corpus" in assessment.notes


def test_clear_rule_passes_only_with_ingested_citation(config, tmp_path, session):
    corpus = LegalCorpus(session)
    corpus.ingest_text(
        jurisdiction="IN",
        citation="Real Act s.1",
        source_url="https://example.gov/act",
        body="the operative text a human actually read",
        supplied_by="a human",
    )
    session.commit()
    path = _write_rules(
        tmp_path,
        """
version: 1
rules:
  - id: r1
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CLEAR
    citations: ["Real Act s.1"]
    notes: n
    reviewed_by: "A Lawyer"
    reviewed_at: "2026-01-01T00:00:00+05:30"
""",
    )
    gate = LegalGate(config, corpus, ruleset_path=path)
    decision = gate.decide(make_spec())
    assert decision.status is LegalStatus.CLEAR
    assert decision.allowed_without_human


def test_strictest_matching_rule_wins(config, tmp_path, session):
    corpus = LegalCorpus(session)
    corpus.ingest_text(
        jurisdiction="IN",
        citation="Real Act s.1",
        source_url="https://example.gov/act",
        body="text",
        supplied_by="human",
    )
    session.commit()
    path = _write_rules(
        tmp_path,
        """
version: 1
rules:
  - id: permissive
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CLEAR
    citations: ["Real Act s.1"]
    reviewed_by: "A Lawyer"
  - id: strict
    jurisdiction: IN
    match: {strategy_key_pattern: "^test:"}
    status: AMBIGUOUS
    citations: ["Real Act s.1"]
""",
    )
    gate = LegalGate(config, corpus, ruleset_path=path)
    assert gate.evaluate(make_spec(key="test:one")).status is LegalStatus.AMBIGUOUS


def test_conditional_without_conditions_is_downgraded(config, tmp_path):
    path = _write_rules(
        tmp_path,
        """
version: 1
rules:
  - id: r1
    jurisdiction: IN
    match: {scanner: capital_yield}
    status: CONDITIONAL
    citations: ["X"]
""",
    )
    gate = LegalGate(config, ruleset_path=path)
    assert any("CONDITIONAL but lists no conditions" in p for p in gate.problems)


def test_corpus_requires_citation_and_supplier(session):
    corpus = LegalCorpus(session)
    with pytest.raises(ValueError, match="citation is mandatory"):
        corpus.ingest_text(
            jurisdiction="IN",
            citation="  ",
            source_url="https://x.test",
            body="text",
            supplied_by="human",
        )
    with pytest.raises(ValueError, match="supplied_by"):
        corpus.ingest_text(
            jurisdiction="IN",
            citation="c",
            source_url="https://x.test",
            body="text",
            supplied_by="",
        )
    with pytest.raises(ValueError, match="empty legal text"):
        corpus.ingest_text(
            jurisdiction="IN",
            citation="c",
            source_url="https://x.test",
            body="   ",
            supplied_by="human",
        )


def test_corpus_deduplicates_identical_text(session):
    corpus = LegalCorpus(session)
    kwargs = dict(
        jurisdiction="IN",
        citation="Act s.1",
        source_url="https://x.test",
        body="same text",
        supplied_by="human",
    )
    a = corpus.ingest_text(**kwargs)
    b = corpus.ingest_text(**kwargs)
    assert a.id == b.id


def test_gate_health_reports_fail_closed(config, session):
    gate = LegalGate(config, LegalCorpus(session), ruleset_path=SHIPPED_RULES)
    health = gate.health()
    assert health["fail_closed"] is True
    assert "not legal advice" in health["disclaimer"]
    assert health["corpus_coverage"] == {"IN": 0, "US": 0}
    assert datetime.fromisoformat(health["checked_at"]).tzinfo == timezone.utc
