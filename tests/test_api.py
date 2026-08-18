"""Phase 0 — the HTTP surface, including the health endpoint."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models.db_models import Base


@pytest.fixture()
def client(tmp_path, monkeypatch, config):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'api.db'}")
    from app.config import reload_config
    from app.db import get_engine, reset_engine

    reset_engine()
    Base.metadata.create_all(get_engine())
    reload_config()

    from app.main import app

    with TestClient(app) as c:
        yield c
    reset_engine()
    reload_config()


def test_health_is_ok_when_wired_up(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["components"]["database"]["ok"] is True
    assert body["components"]["config"]["ok"] is True
    assert body["components"]["config"]["ready_for_execution"] is True
    assert body["components"]["kill_switch"]["halted"] is False


def test_health_reports_degraded_instead_of_crashing(client, monkeypatch):
    from app.db import reset_engine

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://nobody@127.0.0.1:1/none")
    reset_engine()
    body = client.get("/health").json()
    assert body["status"] == "degraded"
    assert body["components"]["database"]["ok"] is False


def test_config_endpoint_hides_secrets(client):
    body = client.get("/config").json()
    assert body["ready_for_execution"] is True
    assert body["people"][0]["pan_last4"] == "234F"
    assert "ABCDE1234F" not in str(body)
    assert "FIRST-PASS ESTIMATE" in body["tax"]["disclaimer"]


def test_scan_endpoint_returns_no_fabricated_strategies(client):
    body = client.post("/scan").json()
    assert body["strategies"] == []
    scanners = {r["scanner"]: r for r in body["results"]}
    assert scanners["arbitrage"]["ran"] is False


def test_manual_offer_endpoint_rejects_incomplete_records(client):
    response = client.post("/admin/manual-offers/capital_yield", json={"title": "vague"})
    assert response.status_code == 422
    assert "missing required field" in response.json()["detail"]


def test_manual_offer_endpoint_accepts_a_complete_record(client):
    from datetime import datetime, timedelta, timezone

    record = {
        "id": "api-offer-1",
        "title": "Bank Y bonus",
        "kind": "BANK_BONUS",
        "jurisdiction": "IN",
        "person": "person_a",
        "capital_required_usd": 3,
        "payout_usd": 1,
        "horizon_days": 30,
        "confidence": 0.9,
        "observed_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "observed_by": "person_a",
        "source_url": "https://banky.test/bonus",
    }
    assert client.post("/admin/manual-offers/capital_yield", json=record).status_code == 201
    listed = client.get("/admin/manual-offers/capital_yield").json()
    assert listed["records"][0]["id"] == "api-offer-1"
    # ...and it now shows up in a scan, attributed to a real observation.
    strategies = client.post("/scan").json()["strategies"]
    assert strategies[0]["observed_by"] == "person_a"
    assert "banky.test" in strategies[0]["source"]


def test_unknown_manual_section_is_404(client):
    assert client.get("/admin/manual-offers/nonsense").status_code == 404


def test_legal_health_reports_the_empty_corpus(client):
    body = client.get("/legal/health").json()
    assert body["rules_loaded"] == 0
    assert body["fail_closed"] is True
    assert body["corpus_coverage"] == {"IN": 0, "US": 0}


def test_legal_sources_are_real_publishers(client):
    body = client.get("/legal/sources").json()
    urls = [s["url"] for s in body["sources"]]
    assert any("incometaxindia.gov.in" in u for u in urls)
    assert any("rbi.org.in" in u for u in urls)
    assert all(u.startswith("https://") for u in urls)


def test_corpus_ingestion_requires_real_content(client):
    bad = client.post(
        "/legal/corpus",
        json={
            "jurisdiction": "IN",
            "citation": "Act s.1",
            "source_url": "https://example.gov/a",
            "body": "   ",
            "supplied_by": "K",
        },
    )
    assert bad.status_code == 422


def test_dry_run_cycle_endpoint_moves_nothing(client):
    body = client.post("/cycle/dry-run").json()
    assert body["halted"] is False
    assert body["stage"] == "DRY_RUN"
    assert body["approval_forced"] is True
    assert client.get("/ledger").json()["total_holdings_usd"] == "0.0000"


def test_killswitch_conditions_are_readable(client):
    body = client.get("/killswitch").json()
    assert body["deadline_breached"] is False
    # Nothing has been deposited yet. Holdings of 0 on an unfunded agent are not
    # a floor breach — otherwise a fresh install would halt itself on first run.
    assert body["ever_funded"] is False
    assert body["total_holdings_usd"] == "0.0000"
    assert body["floor_breached"] is False
    assert body["trigger"] is None


def test_killswitch_fire_requires_the_exact_phrase(client):
    response = client.post(
        "/killswitch/fire", json={"fired_by": "K", "reason": "testing", "confirm": "yes"}
    )
    assert response.status_code == 400


def test_killswitch_fire_halts_the_agent(client):
    response = client.post(
        "/killswitch/fire",
        json={
            "fired_by": "K",
            "reason": "testing the sandbox",
            "confirm": "FIRE-THE-KILL-SWITCH",
        },
    )
    assert response.status_code == 200
    assert response.json()["trigger"] == "MANUAL"
    assert client.get("/health").json()["status"] == "halted"
    assert client.post("/cycle/dry-run").json()["halted"] is True


def test_approval_flow_over_http(client):
    from app.db import get_sessionmaker
    from app.execution.approval import ApprovalGate

    with get_sessionmaker()() as session:
        approval = ApprovalGate(session).request(
            subject_kind="execution",
            subject_id="abc",
            person="person_a",
            summary="do the thing",
        )
        approval_id = approval.id

    listed = client.get("/approvals").json()["pending"]
    assert [a["id"] for a in listed] == [approval_id]

    response = client.post(
        f"/approvals/{approval_id}",
        json={"approve": True, "decided_by": "K", "note": "checked", "result": {"amount_usd": "1"}},
    )
    assert response.json()["status"] == "APPROVED"
    assert response.json()["decided_by"] == "K"
    assert client.get("/approvals").json()["pending"] == []

    # A second decision is refused: decisions are final.
    assert (
        client.post(
            f"/approvals/{approval_id}", json={"approve": False, "decided_by": "K"}
        ).status_code
        == 409
    )


def test_approval_requires_a_named_decider_over_http(client):
    from app.db import get_sessionmaker
    from app.execution.approval import ApprovalGate

    with get_sessionmaker()() as session:
        approval_id = ApprovalGate(session).request(
            subject_kind="execution", subject_id="x", person="person_a", summary="s"
        ).id
    assert (
        client.post(f"/approvals/{approval_id}", json={"approve": True}).status_code == 422
    )


def test_tax_report_endpoint_is_stamped(client):
    body = client.get("/tax/report").json()
    assert body["STATUS"] == "UNREVIEWED — DO NOT FILE"
    assert "FIRST-PASS ESTIMATE" in body["DISCLAIMER"]


def test_status_endpoint(client):
    body = client.get("/status").json()
    assert body["highest_permitted_stage"] == "DRY_RUN"
    assert body["approval_forced"] is True
    assert body["track_record"]["staged_successes"] == 0


def test_console_is_served_or_says_it_is_not_built(client):
    """`/ui` is the React console. It is a build artefact, so it may be absent."""
    response = client.get("/ui/", follow_redirects=True)
    assert response.status_code in (200, 503)
    if response.status_code == 503:
        assert "npm --prefix ui run build" in response.text
    else:
        assert "<div id=\"root\">" in response.text


def test_console_never_exposes_a_live_execution_control(client):
    """The SPA may only call endpoints that exist, and none of them execute live."""
    from pathlib import Path

    import app.main as main

    index = Path(main.STATIC_DIR) / "index.html"
    if not index.exists():
        pytest.skip("console not built")
    bundles = list((Path(main.STATIC_DIR) / "assets").glob("*.js"))
    assert bundles, "a built console must ship at least one JS bundle"
    source = "\n".join(b.read_text(encoding="utf-8", errors="ignore") for b in bundles)
    for forbidden in ("/cycle/live", "live=true", "live:!0", '"live":true'):
        assert forbidden not in source, f"console references a live-execution path: {forbidden}"


def test_no_http_endpoint_can_execute_live(client):
    """The OpenAPI surface must expose no live-execution path."""
    paths = client.get("/openapi.json").json()["paths"]
    assert "/cycle/live" not in paths
    for path, methods in paths.items():
        for method, spec in methods.items():
            body = str(spec)
            assert "live=True" not in body, f"{method} {path} hints at live execution"
