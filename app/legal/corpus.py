"""Legal corpus ingestion.

Scope, deliberately narrow:

* This module *stores* legal source text with a citation, a URL and a retrieval
  timestamp. It can fetch the raw bytes of a public document over HTTP.
* It does **not** summarise, interpret, or classify that text, and it never
  generates legal content. Turning statute into a machine-checkable rule is a
  human job — those rules live in ``config/legal_rules.yaml`` and each one must
  cite a corpus document.

The registry below lists the real public sources a human should pull from. None
of them are fetched automatically at import time: several are JS-driven portals
or serve PDFs behind session cookies, so the honest default is "an operator
downloads the document and runs ``ingest_file``".
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import LegalCorpusDoc


@dataclass(frozen=True)
class LegalSource:
    key: str
    jurisdiction: str
    title: str
    url: str
    retrieval: str  # "http" if a plain GET yields the text, else "manual"
    notes: str


# Real, publicly published primary sources. URLs are the official publishers.
SOURCE_REGISTRY: tuple[LegalSource, ...] = (
    LegalSource(
        key="in_income_tax_act_1961",
        jurisdiction="IN",
        title="Income-tax Act, 1961 (as amended)",
        url="https://incometaxindia.gov.in/pages/acts/income-tax-act.aspx",
        retrieval="manual",
        notes=(
            "Section-wise HTML/PDF behind a section picker. TODO(human): download the "
            "sections relevant to each strategy class (e.g. income heads, presumptive "
            "taxation) and ingest_file() them with the exact section citation."
        ),
    ),
    LegalSource(
        key="in_rbi_master_circulars",
        jurisdiction="IN",
        title="RBI Master Circulars & Master Directions index",
        url="https://www.rbi.org.in/Scripts/BS_ViewMasCirculardetails.aspx",
        retrieval="manual",
        notes=(
            "TODO(human): identify and ingest the circulars that actually bear on the "
            "activity in question (e.g. LRS limits, inward remittance rules, "
            "prepaid/payment aggregator directions). Do not assume coverage."
        ),
    ),
    LegalSource(
        key="in_fema_1999",
        jurisdiction="IN",
        title="Foreign Exchange Management Act, 1999 and rules",
        url="https://www.rbi.org.in/scripts/Fema.aspx",
        retrieval="manual",
        notes=(
            "Governs cross-border receipts/payments, which most USD-denominated "
            "strategies touch. TODO(human): ingest the applicable regulations."
        ),
    ),
    LegalSource(
        key="in_sebi_legal",
        jurisdiction="IN",
        title="SEBI Acts, Rules and Regulations index",
        url="https://www.sebi.gov.in/legal.html",
        retrieval="manual",
        notes="TODO(human): required before any securities-adjacent strategy is cleared.",
    ),
    LegalSource(
        key="us_irc_title26",
        jurisdiction="US",
        title="26 U.S. Code (Internal Revenue Code), Cornell LII",
        url="https://www.law.cornell.edu/uscode/text/26",
        retrieval="http",
        notes=(
            "Plain HTML, fetchable. Still requires a human to select the operative "
            "sections; the fetcher stores raw text only."
        ),
    ),
    LegalSource(
        key="us_irs_pub_index",
        jurisdiction="US",
        title="IRS publications index",
        url="https://www.irs.gov/forms-instructions",
        retrieval="http",
        notes="TODO(human): ingest only the publications you have actually read.",
    ),
)


def source(key: str) -> LegalSource:
    for s in SOURCE_REGISTRY:
        if s.key == key:
            return s
    raise KeyError(f"unknown legal source {key!r}")


def _checksum(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class LegalCorpus:
    """Persisted store of verified legal source text."""

    def __init__(self, session: Session):
        self.session = session

    def ingest_text(
        self,
        *,
        jurisdiction: str,
        citation: str,
        source_url: str,
        body: str,
        supplied_by: str,
        retrieved_at: datetime | None = None,
    ) -> LegalCorpusDoc:
        """Store operator-verified legal text.

        ``supplied_by`` is mandatory and must name the human who read the source.
        """
        if not body.strip():
            raise ValueError("refusing to ingest empty legal text")
        if not citation.strip():
            raise ValueError("a citation is mandatory — untraceable text is unusable")
        if not supplied_by.strip():
            raise ValueError("supplied_by must name the human who verified this text")

        checksum = _checksum(body)
        existing = self.session.execute(
            select(LegalCorpusDoc).where(LegalCorpusDoc.checksum == checksum)
        ).scalar_one_or_none()
        if existing is not None:
            return existing

        doc = LegalCorpusDoc(
            jurisdiction=jurisdiction.upper(),
            citation=citation.strip(),
            source_url=source_url,
            retrieved_at=retrieved_at or datetime.now(timezone.utc),
            supplied_by=supplied_by,
            body=body,
            checksum=checksum,
        )
        self.session.add(doc)
        self.session.flush()
        return doc

    def ingest_file(
        self,
        path: str | Path,
        *,
        jurisdiction: str,
        citation: str,
        source_url: str,
        supplied_by: str,
    ) -> LegalCorpusDoc:
        path = Path(path)
        return self.ingest_text(
            jurisdiction=jurisdiction,
            citation=citation,
            source_url=source_url,
            body=path.read_text(encoding="utf-8", errors="replace"),
            supplied_by=supplied_by,
        )

    def fetch_source(self, key: str, *, supplied_by: str, timeout: float = 30.0):
        """Fetch a registry source over HTTP and store its raw text.

        Only sources marked ``retrieval="http"`` are attempted. The stored body is
        the unmodified response text — no extraction, no summarisation. A human
        still has to read it and author the rule.
        """
        import httpx

        src = source(key)
        if src.retrieval != "http":
            raise RuntimeError(
                f"{key} is not plain-HTTP retrievable ({src.notes}). Download it by "
                f"hand and use ingest_file()."
            )
        response = httpx.get(src.url, timeout=timeout, follow_redirects=True)
        response.raise_for_status()
        return self.ingest_text(
            jurisdiction=src.jurisdiction,
            citation=f"{src.title} (retrieved verbatim)",
            source_url=str(response.url),
            body=response.text,
            supplied_by=supplied_by,
        )

    def citations(self, jurisdiction: str | None = None) -> list[str]:
        stmt = select(LegalCorpusDoc.citation)
        if jurisdiction:
            stmt = stmt.where(LegalCorpusDoc.jurisdiction == jurisdiction.upper())
        return [row[0] for row in self.session.execute(stmt).all()]

    def has_citation(self, citation: str) -> bool:
        return (
            self.session.execute(
                select(LegalCorpusDoc.id).where(LegalCorpusDoc.citation == citation)
            ).first()
            is not None
        )

    def coverage(self, jurisdictions: tuple[str, ...]) -> dict[str, int]:
        return {
            j: len(self.citations(j)) for j in jurisdictions
        }
