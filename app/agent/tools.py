"""Tools the local model may call.

Every tool here is **read-only**. None writes to the ledger, sets a
``legal_status``, creates an approval, or moves a cent. The agent's product is a
*draft note for a human to read* — the design rules are unchanged:

* it may not produce a number the system acts on (rule 1), and
* it may not classify legality (rule 2 — only a human-authored rule can).

Tool results carry their own provenance so the trace UI can show which passage
an assertion came from, and so a human can reopen it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models.db_models import LegalCorpusDoc

MAX_PASSAGE_CHARS = 1200


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[..., Any]

    def schema(self) -> dict:
        """Ollama uses the OpenAI-style function-tool shape."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


# --------------------------------------------------------------- retrieval --
_EMBEDDER = None


def _embedder():
    """Load bge-m3 once per process. Absent torch -> caller falls back."""
    global _EMBEDDER
    if _EMBEDDER is None:
        from sentence_transformers import SentenceTransformer

        _EMBEDDER = SentenceTransformer(
            os.environ.get("AGENT_EMBED_MODEL", "BAAI/bge-m3")
        )
    return _EMBEDDER


def _passages(session: Session) -> list[LegalCorpusDoc]:
    return list(session.execute(select(LegalCorpusDoc)).scalars())


def search_legal_corpus(session: Session, query: str, top_k: int = 4) -> dict:
    """Rank ingested legal passages against a query.

    Semantic search via bge-m3 when it is installed; otherwise a plain keyword
    scan, clearly labelled as such. It never invents a passage: an empty corpus
    returns zero results and says so.
    """
    docs = _passages(session)
    if not docs:
        return {
            "method": "none",
            "results": [],
            "note": (
                "The legal corpus is empty. Nothing has been ingested yet, so there is "
                "nothing to search. A human must ingest verified primary sources first."
            ),
        }

    bodies = [d.body[:4000] for d in docs]
    try:
        model = _embedder()
        vectors = model.encode(bodies, normalize_embeddings=True)
        query_vector = model.encode([query], normalize_embeddings=True)[0]
        scored = sorted(
            ((float(v @ query_vector), d) for v, d in zip(vectors, docs)),
            key=lambda pair: -pair[0],
        )
        method = "bge-m3 (semantic)"
    except Exception as exc:  # torch/sentence-transformers absent, or load failure
        terms = [t for t in query.lower().split() if len(t) > 2]
        scored = sorted(
            (
                (sum(d.body.lower().count(t) for t in terms) / max(len(terms), 1), d)
                for d in docs
            ),
            key=lambda pair: -pair[0],
        )
        method = f"keyword fallback ({type(exc).__name__}: semantic search unavailable)"

    return {
        "method": method,
        "results": [
            {
                "citation": d.citation,
                "jurisdiction": d.jurisdiction,
                "score": round(score, 3),
                "source_url": d.source_url,
                "excerpt": d.body[:MAX_PASSAGE_CHARS],
                "truncated": len(d.body) > MAX_PASSAGE_CHARS,
            }
            for score, d in scored[:top_k]
        ],
    }


def read_corpus_document(session: Session, citation: str) -> dict:
    """Read one ingested passage in full, by exact citation."""
    doc = session.execute(
        select(LegalCorpusDoc).where(LegalCorpusDoc.citation == citation)
    ).scalar_one_or_none()
    if doc is None:
        available = [c for (c,) in session.execute(select(LegalCorpusDoc.citation)).all()]
        return {
            "found": False,
            "note": f"No document cited {citation!r}.",
            "available_citations": available,
        }
    return {
        "found": True,
        "citation": doc.citation,
        "jurisdiction": doc.jurisdiction,
        "source_url": doc.source_url,
        "supplied_by": doc.supplied_by,
        "retrieved_at": doc.retrieved_at.isoformat(),
        "body": doc.body[:8000],
        "truncated": len(doc.body) > 8000,
    }


def list_scanned_strategies(config: AppConfig, session: Session) -> dict:
    """What the scanners currently see. Real observations only, or nothing."""
    from app.ledger import CapitalLedgerRepo
    from app.scanners.registry import run_all

    results = run_all(config, CapitalLedgerRepo(session).deployable())
    return {
        "scanners": [r.summary() for r in results],
        "strategies": [
            {
                "strategy_key": s.strategy_key,
                "title": s.title,
                "person": s.person,
                "jurisdiction": s.jurisdiction,
                "resource_kind": s.resource_kind.value,
                "capital_required_usd": str(s.capital_required_usd),
                "time_required_hrs": str(s.time_required_hrs),
                "expected_return_usd": str(s.expected_return_usd),
                "confidence": s.confidence,
                "observed_by": s.provenance.observed_by,
                "source": s.provenance.source_ref,
            }
            for r in results
            for s in r.specs
        ],
    }


def get_agent_status(config: AppConfig, session: Session) -> dict:
    """Capital, hours, autonomy stage, kill switch and legal-gate health."""
    from app.legal.corpus import LegalCorpus
    from app.legal.gate import LegalGate
    from app.orchestrator import Orchestrator

    orch = Orchestrator(config, session, legal_gate=LegalGate(config, LegalCorpus(session)))
    status = orch.status()
    return {
        "deployment": status["deployment"],
        "capital": status["capital"],
        "hours_available": status["hours_available"],
        "highest_permitted_stage": status["highest_permitted_stage"],
        "kill_switch": status["kill_switch"],
        "legal_gate": status["legal_gate"],
        "pending_approvals": len(status["pending_approvals"]),
    }


# -------------------------------------------------------------- web access --
def web_search(query: str, max_results: int = 6) -> dict:
    """Search the open web via DuckDuckGo.

    This is the one tool that sends anything off the machine. It transmits the
    query text only — never PAN, bank details, or ledger figures, none of which
    are reachable from here. Enabled in Explore mode; off in Earn mode.
    """
    try:
        from ddgs import DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # older package name
        except ImportError:
            return {
                "available": False,
                "note": (
                    "Web search is not installed. Run: pip install ddgs — until "
                    "then answer only from the ingested corpus, and say that the "
                    "web was not consulted."
                ),
            }
    try:
        with DDGS() as ddgs:
            hits = list(ddgs.text(query, max_results=max(1, min(int(max_results), 10))))
    except Exception as exc:
        return {
            "available": False,
            "note": f"Web search failed ({type(exc).__name__}: {exc}). Do not guess.",
        }

    return {
        "available": True,
        "query": query,
        "results": [
            {
                "title": h.get("title", ""),
                "url": h.get("href") or h.get("link", ""),
                "snippet": (h.get("body") or "")[:600],
            }
            for h in hits
        ],
        "caveat": (
            "Search snippets are unverified third-party text. Treat any figure "
            "here as a claim to check, not a fact to act on."
        ),
    }


# ---------------------------------------------------------------- registry --
def build_tools(
    config: AppConfig, session: Session, *, web_access: bool = False
) -> dict[str, Tool]:
    web_tools = (
        [
            Tool(
                name="web_search",
                description=(
                    "Search the open web for concrete, current earning opportunities "
                    "— rates, offers, payouts, eligibility rules. Use it when the "
                    "ingested corpus cannot answer. Results are unverified claims "
                    "from third parties, so quote them as claims, never as facts."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "What to search for, as you would type it.",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "How many results to return (default 6, max 10).",
                        },
                    },
                    "required": ["query"],
                },
                run=lambda query, max_results=6: web_search(query, max_results),
            )
        ]
        if web_access
        else []
    )

    return {
        t.name: t
        for t in web_tools
        + [
            Tool(
                name="search_legal_corpus",
                description=(
                    "Search the ingested legal corpus for passages relevant to a question. "
                    "Call this before making any claim about what a rule says. Returns "
                    "ranked passages with citations and excerpts. Returns nothing if no "
                    "legal text has been ingested — in that case say so rather than "
                    "answering from memory."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "What to look for, in plain language.",
                        },
                        "top_k": {
                            "type": "integer",
                            "description": "How many passages to return (default 4).",
                        },
                    },
                    "required": ["query"],
                },
                run=lambda query, top_k=4: search_legal_corpus(session, query, int(top_k)),
            ),
            Tool(
                name="read_corpus_document",
                description=(
                    "Read one ingested legal passage in full, by its exact citation. Use "
                    "after search_legal_corpus when an excerpt is not enough to answer."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "citation": {
                            "type": "string",
                            "description": "Exact citation string from a search result.",
                        }
                    },
                    "required": ["citation"],
                },
                run=lambda citation: read_corpus_document(session, citation),
            ),
            Tool(
                name="list_scanned_strategies",
                description=(
                    "List the income strategies the scanners currently see, with their "
                    "capital, hours, expected return and who observed each one. Use this "
                    "when the question is about what the agent could actually do."
                ),
                parameters={"type": "object", "properties": {}},
                run=lambda: list_scanned_strategies(config, session),
            ),
            Tool(
                name="get_agent_status",
                description=(
                    "Current capital, hours available per person, autonomy stage, kill "
                    "switch conditions and legal-gate health."
                ),
                parameters={"type": "object", "properties": {}},
                run=lambda: get_agent_status(config, session),
            ),
        ]
    }


def render_result(value: Any, limit: int = 6000) -> str:
    """Tool output as the model sees it. Truncation is stated, never silent."""
    text = json.dumps(value, indent=2, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated at {limit} characters]"
