"""FastAPI surface.

This is an admin/operator console for two people, not a public product. Nothing
here is a money-moving endpoint: the only writes are (a) recording real observed
offers, (b) recording human decisions, (c) triggering a dry-run cycle, and
(d) firing the kill switch. Live execution is CLI-only and interactive, so a
mis-clicked request cannot deploy capital.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import __version__
from app.config import get_config
from app.execution.approval import ApprovalGate
from app.killswitch.daemon import KillSwitchDaemon
from app.killswitch.state import halt_reason, is_halted
from app.ledger import CapitalLedgerRepo
from app.models.db_models import CycleRun
from app.legal.corpus import SOURCE_REGISTRY, LegalCorpus
from app.legal.gate import LegalGate
from app.models.enums import ExecutionStage, KillSwitchTrigger
from app.orchestrator import Orchestrator
from app.scanners.manual_entry import ManualEntryError, append_record, load_records
from app.scanners.registry import run_all
from app.tax.estimator import build_tax_report

app = FastAPI(
    title="Autonomous Income Agent (private)",
    version=__version__,
    description=(
        "Private 2-person income agent. Every legal and tax output is a first-pass "
        "estimate requiring professional review."
    ),
)

MANUAL_SECTIONS = {
    "capital_yield": "capital_yield_offers",
    "time_labor": "time_labor_offers",
    "http_json_rate": "http_json_rate_sources",
    "upwork_api": "upwork_api_queries",
}


def db() -> Any:
    from app.db import get_session

    yield from get_session()


# ---------------------------------------------------------------- health ----
@app.get("/health")
def health() -> dict:
    """Never raises. Reports degradation instead of dying, so it is diagnosable."""
    out: dict = {
        "status": "ok",
        "version": __version__,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "components": {},
    }
    try:
        config = get_config()
        out["components"]["config"] = {
            "ok": True,
            "path": config.source_path,
            "ready_for_execution": config.is_ready_for_execution(),
            "missing_secrets": list(config.missing_secrets),
        }
        if not config.is_ready_for_execution():
            out["status"] = "degraded"
    except Exception as exc:  # health must report, never raise
        out["components"]["config"] = {"ok": False, "error": str(exc)}
        out["status"] = "degraded"

    try:
        from app.db import get_engine

        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        out["components"]["database"] = {"ok": True}
    except Exception as exc:
        out["components"]["database"] = {"ok": False, "error": str(exc)}
        out["status"] = "degraded"

    try:
        from app.db import get_sessionmaker
        from app.environment import claim, describe

        with get_sessionmaker()() as session:
            # Claiming is idempotent and raises on a cross-environment mismatch,
            # so /health is where an operator finds out they pointed a prod
            # container at the dev database.
            claim(session, note="claimed on health check")
            deployment = describe(session)
            halted = is_halted(session)
            reason = halt_reason(session) if halted else None
        out["deployment"] = deployment
        out["components"]["kill_switch"] = {"ok": True, "halted": halted, "reason": reason}
        if halted:
            out["status"] = "halted"
    except Exception as exc:
        out["components"]["kill_switch"] = {"ok": False, "error": str(exc)}
        out["deployment"] = {"error": str(exc)}
        out["status"] = "degraded"
    return out


@app.get("/config")
def read_config() -> dict:
    return get_config().public_dict()


@app.get("/cycles")
def cycles(limit: int = 8, session: Session = Depends(db)) -> dict:
    """Recent weekly cycles — this is what drives the no-viable-strategy trigger."""
    rows = list(
        session.execute(
            select(CycleRun).order_by(CycleRun.week_start.desc()).limit(limit)
        ).scalars()
    )
    return {
        "cycles": [
            {
                "week_start": r.week_start.isoformat(),
                "strategies_found": r.strategies_found,
                "strategies_cleared": r.strategies_cleared,
                "plan_feasible": r.plan_feasible,
                "executions_started": r.executions_started,
                "notes": r.notes,
            }
            for r in rows
        ]
    }


@app.get("/status")
def status(session: Session = Depends(db)) -> dict:
    config = get_config()
    corpus = LegalCorpus(session)
    orch = Orchestrator(config, session, legal_gate=LegalGate(config, corpus))
    return orch.status()


# ----------------------------------------------------------------- scan ----
@app.post("/scan")
def scan(session: Session = Depends(db)) -> dict:
    """Run every enabled scanner. Read-only; produces no executions."""
    config = get_config()
    deployable = CapitalLedgerRepo(session).deployable()
    results = run_all(config, deployable)
    return {
        "deployable_capital_usd": str(deployable),
        "results": [r.summary() for r in results],
        "strategies": [
            {
                "strategy_key": s.strategy_key,
                "title": s.title,
                "person": s.person,
                "resource_kind": s.resource_kind.value,
                "capital_required_usd": str(s.capital_required_usd),
                "time_required_hrs": str(s.time_required_hrs),
                "expected_return_usd": str(s.expected_return_usd),
                "confidence": s.confidence,
                "source": s.provenance.source_ref,
                "observed_by": s.provenance.observed_by,
            }
            for r in results
            for s in r.specs
        ],
    }


# ------------------------------------------------------- manual entries ----
@app.get("/admin/manual-offers/{section}")
def list_manual(section: str) -> dict:
    if section not in MANUAL_SECTIONS:
        raise HTTPException(404, f"unknown section; expected one of {list(MANUAL_SECTIONS)}")
    return {"section": section, "records": load_records(MANUAL_SECTIONS[section])}


@app.post("/admin/manual-offers/{section}", status_code=201)
def add_manual(section: str, record: dict) -> dict:
    """Record a real, human-observed offer. Validation rejects anything vague."""
    if section not in MANUAL_SECTIONS:
        raise HTTPException(404, f"unknown section; expected one of {list(MANUAL_SECTIONS)}")
    try:
        written = append_record(MANUAL_SECTIONS[section], record)
    except ManualEntryError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"section": section, "record": written}


# ------------------------------------------------------------ approvals ----
class Decision(BaseModel):
    approve: bool
    decided_by: str = Field(min_length=1, description="the human making this call")
    note: str = ""
    result: dict | None = Field(
        default=None,
        description="observed outcome for execution-step approvals, e.g. {'amount_usd': '1.50'}",
    )


@app.get("/approvals")
def list_approvals(session: Session = Depends(db)) -> dict:
    gate = ApprovalGate(session)
    return {
        "pending": [
            {
                "id": a.id,
                "kind": a.subject_kind,
                "subject": a.subject_id,
                "person": a.person,
                "summary": a.summary,
                "details": a.details,
                "created_at": a.created_at.isoformat(),
            }
            for a in gate.pending()
        ]
    }


@app.post("/approvals/{approval_id}")
def decide_approval(
    approval_id: str, decision: Decision, session: Session = Depends(db)
) -> dict:
    gate = ApprovalGate(session)
    try:
        approval = gate.decide(
            approval_id,
            approve=decision.approve,
            decided_by=decision.decided_by,
            note=decision.note,
            result=decision.result,
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "id": approval.id,
        "status": approval.status,
        "decided_by": approval.decided_by,
        "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
    }


# ---------------------------------------------------------------- legal ----
class CorpusDoc(BaseModel):
    jurisdiction: str = Field(min_length=2, max_length=2)
    citation: str = Field(min_length=3)
    source_url: str = Field(min_length=8)
    body: str = Field(min_length=1)
    supplied_by: str = Field(min_length=1)


@app.get("/legal/health")
def legal_health(session: Session = Depends(db)) -> dict:
    config = get_config()
    return LegalGate(config, LegalCorpus(session)).health()


@app.get("/legal/sources")
def legal_sources() -> dict:
    return {
        "note": (
            "Primary sources a human must read and ingest. Nothing in this system "
            "generates legal text or infers a rule from it."
        ),
        "sources": [
            {
                "key": s.key,
                "jurisdiction": s.jurisdiction,
                "title": s.title,
                "url": s.url,
                "retrieval": s.retrieval,
                "notes": s.notes,
            }
            for s in SOURCE_REGISTRY
        ],
    }


@app.post("/legal/corpus", status_code=201)
def ingest_corpus(doc: CorpusDoc, session: Session = Depends(db)) -> dict:
    corpus = LegalCorpus(session)
    try:
        row = corpus.ingest_text(**doc.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    return {"id": row.id, "citation": row.citation, "checksum": row.checksum}


# ---------------------------------------------------------------- cycle ----
@app.post("/cycle/dry-run")
def cycle_dry_run(session: Session = Depends(db)) -> dict:
    """Run a full weekly cycle in dry-run mode. Cannot move money."""
    config = get_config()
    orch = Orchestrator(config, session, legal_gate=LegalGate(config, LegalCorpus(session)))
    return orch.run_cycle(live=False, stage=ExecutionStage.DRY_RUN).as_dict()


# ----------------------------------------------------------- kill switch ----
class FireRequest(BaseModel):
    fired_by: str = Field(min_length=1)
    reason: str = Field(min_length=3)
    confirm: str = Field(description="must be exactly FIRE-THE-KILL-SWITCH")


@app.get("/killswitch")
def killswitch_conditions(session: Session = Depends(db)) -> dict:
    config = get_config()
    daemon = KillSwitchDaemon(config, session)
    return daemon.evaluate().as_dict()


@app.post("/killswitch/fire")
def killswitch_fire(req: FireRequest, session: Session = Depends(db)) -> dict:
    if req.confirm != "FIRE-THE-KILL-SWITCH":
        raise HTTPException(400, "confirm must be exactly 'FIRE-THE-KILL-SWITCH'")
    config = get_config()
    daemon = KillSwitchDaemon(config, session)
    report = daemon.fire(KillSwitchTrigger.MANUAL)
    return {"fired_by": req.fired_by, "reason": req.reason, **report.as_dict()}


# ------------------------------------------------------------------ tax ----
@app.get("/tax/report")
def tax_report(session: Session = Depends(db)) -> dict:
    return build_tax_report(get_config(), session)


# ---------------------------------------------------------------- ledger ----
@app.get("/ledger")
def ledger(session: Session = Depends(db)) -> dict:
    repo = CapitalLedgerRepo(session)
    return {
        "deployable_usd": str(repo.deployable()),
        "deployed_usd": str(repo.deployed()),
        "tax_reserve_usd": str(repo.tax_reserve()),
        "total_holdings_usd": str(repo.total_holdings()),
        "by_person_deployable": {k: str(v) for k, v in repo.balances_by_person().items()},
        "loss_today_usd": str(repo.loss_today()),
        "note": "balances are derived by summing append-only ledger rows",
    }


# -------------------------------------- local agent -----------------------------------------
class AgentRun(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    # Explore / Earn — deliberately not dev/prod, which already means "which
    # database am I writing to". Anything unrecognised falls back to Explore,
    # the mode that spends nothing.
    mode: str = Field(default="explore")


@app.get("/agent/health")
def agent_health() -> dict:
    """Is the local model runtime up? No remote fallback exists."""
    from app.agent import llm
    from app.agent import modes

    out = llm.health()
    out["modes"] = [
        {
            "key": spec.key,
            "label": spec.label,
            "blurb": spec.blurb,
            "web_access": spec.web_access,
        }
        for spec in modes.SPECS.values()
    ]
    return out


@app.post("/agent/run")
def agent_run(req: AgentRun, session: Session = Depends(db)):
    """Stream the agent's trace as server-sent events.

    Read-only: the agent's tools search the legal corpus and read status. It
    cannot execute, approve, or classify — see app/agent/tools.py.
    """
    from app.agent.loop import run_agent

    config = get_config()

    def stream():
        try:
            for event in run_agent(config, session, req.question, req.mode):
                yield event.sse()
        except Exception as exc:  # never leave the UI hanging on an open stream
            from app.agent import events as ev

            yield ev.error(f"{type(exc).__name__}: {exc}").sse()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------- console ----
# The React SPA, built by `npm --prefix ui run build` into app/static. Mounted
# last so it cannot shadow an API route.
#
# The console is read-mostly: it records human decisions and observed offers, and
# it can fire the kill switch. It CANNOT execute live — that is CLI-only, and
# tests/test_api.py asserts no live path exists over HTTP.
STATIC_DIR = Path(__file__).parent / "static"

if (STATIC_DIR / "index.html").exists():
    app.mount("/ui", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
else:  # pragma: no cover - only when the SPA has not been built

    @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
    def ui_not_built() -> HTMLResponse:
        return HTMLResponse(
            "<h1>Console not built</h1><p>Run <code>npm --prefix ui install && "
            "npm --prefix ui run build</code>, or use the Docker image, which "
            "builds it in a node stage.</p>",
            status_code=503,
        )
