"""Phase 2 — TimeLaborScanner.

Finds opportunities that consume *hours* and return money: freelance gigs.

ToS position (see docs/PLATFORM_TOS.md for citations, checked 2026-08-17):

* **Upwork** — scraping is prohibited by their ToS and automation policy;
  unofficial/reverse-engineered APIs are also a breach. There is an official API
  but access must be requested and approved. So: no scraper. The ``UPWORK_API``
  adapter uses the sanctioned GraphQL endpoint with an operator-supplied token
  and query, and is disabled until that token exists.
* **Fiverr** — no public marketplace/job-search API exists at all, and their
  robots.txt disallows every search surface a scanner would need. So: **there is
  no Fiverr adapter**. Naming it in config yields a warning and no data.

Hours produced here are *never* convertible into capital by this scanner or the
solver: a TIME strategy carries ``capital_required_usd == 0`` by construction
(enforced in StrategySpec).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.models.enums import ResourceKind, SourceType
from app.models.strategy import Provenance, StrategySpec
from app.scanners.base import ScanResult, Scanner
from app.scanners.manual_entry import ManualEntryError, load_records, validate_common

SECTION = "time_labor_offers"
NO_ID = "<no id>"
UPWORK_GRAPHQL_URL = "https://api.upwork.com/graphql"
UPWORK_TOKEN_ENV = "UPWORK_API_TOKEN"

# Platforms with no lawful automated discovery path. Never adapt these.
NO_LAWFUL_ADAPTER = {
    "fiverr": (
        "Fiverr exposes no marketplace/job-search API and its robots.txt disallows "
        "the search surfaces a scanner would need; scraping would breach its ToS. "
        "Record Fiverr briefs you saw yourself as MANUAL_ENTRY instead."
    )
}


class TimeLaborScanner(Scanner):
    name = "time_labor"

    # -- skills -------------------------------------------------------------
    def _skills_for(self, person: str) -> dict[str, dict]:
        """Skills graph, supplied by a human in config/agent.yaml.

        Keyed by lowercased skill name. An empty graph means the person has
        declared no skills, so every posting that names required skills is
        rejected — the scanner does not infer capability.
        """
        graph = self.settings.skills if self.settings else {}
        return {s["skill"].lower(): s for s in graph.get(person, ())}

    def _scan(self) -> ScanResult:
        result = ScanResult(scanner=self.name)
        configured = tuple(self.settings.sources) if self.settings else ()

        for platform in (self.settings.platforms if self.settings else ()):
            key = platform.lower()
            if key in NO_LAWFUL_ADAPTER:
                result.warnings.append(
                    f"platform {platform!r}: no adapter exists. {NO_LAWFUL_ADAPTER[key]}"
                )

        if "MANUAL_ENTRY" in configured:
            self._scan_manual(result)
            result.sources_used.append("MANUAL_ENTRY")

        if "UPWORK_API" in configured:
            self._scan_upwork(result)

        for src in configured:
            if src not in ("MANUAL_ENTRY", "UPWORK_API"):
                result.warnings.append(
                    f"source {src!r} has no verified adapter; ignored (nothing invented)"
                )

        self.filter_by_confidence(result)
        self.attributable(result)
        return result

    # -- MANUAL_ENTRY -------------------------------------------------------
    def _scan_manual(self, result: ScanResult) -> None:
        try:
            records = load_records(SECTION)
        except ManualEntryError as exc:
            result.warnings.append(f"manual store unreadable: {exc}")
            return
        if not records:
            result.warnings.append(
                "no manual gig records. Browse the platforms yourself and record real "
                "postings via POST /admin/manual-offers/time_labor — none are generated."
            )
            return
        for record in records:
            try:
                result.specs.append(self._spec_from_record(record))
            except ValueError as exc:  # includes ManualEntryError
                result.rejected.append({"id": record.get("id", NO_ID), "reason": str(exc)})

    def _spec_from_record(self, record: dict) -> StrategySpec:
        rec = validate_common(record)
        person = str(rec["person"])

        hours = Decimal(str(rec.get("time_required_hrs", 0)))
        if hours <= 0:
            raise ManualEntryError("time_required_hrs must be > 0 for a labour strategy")
        if Decimal(str(rec.get("capital_required_usd", 0))) > 0:
            raise ManualEntryError(
                "a gig must not require capital. Hours and money are separate resources; "
                "split it into two strategies if the work genuinely needs both."
            )

        fixed = rec.get("payout_usd")
        hourly = rec.get("hourly_rate_usd")
        if fixed is None and hourly is None:
            raise ManualEntryError(
                "state payout_usd (fixed-price posting) or hourly_rate_usd (as posted). "
                "Neither is inferred from the skills graph."
            )
        if fixed is not None and hourly is not None:
            raise ManualEntryError("give payout_usd or hourly_rate_usd, not both")

        if fixed is not None:
            gross = Decimal(str(fixed))
            basis = f"fixed-price posting: {gross} USD for {hours}h"
        else:
            rate = Decimal(str(hourly))
            gross = (rate * hours).quantize(Decimal("0.0001"))
            basis = f"{rate} USD/h posted x {hours}h"

        # Platform commission is a real cost and must be stated, not guessed.
        fee_pct = rec.get("platform_fee_pct")
        if fee_pct is None:
            raise ManualEntryError(
                "platform_fee_pct is required — the platform's cut is real money. Read "
                "it off the posting/your account; it is not assumed."
            )
        net = (gross * (Decimal("100") - Decimal(str(fee_pct))) / Decimal("100")).quantize(
            Decimal("0.0001")
        )

        # Skills gate: refuse work the named person has not said they can do.
        required = [s.lower() for s in (rec.get("skills_required") or [])]
        known = self._skills_for(person)
        if required:
            unmet = [s for s in required if s not in known]
            if unmet:
                raise ManualEntryError(
                    f"{person} has no declared skill for {unmet}; add it to "
                    f"scanners.time_labor.skills in config if that is wrong"
                )
            floors = [Decimal(str(known[s].get("min_hourly_usd", 0))) for s in required]
            floor = max(floors) if floors else Decimal("0")
            effective_hourly = (net / hours).quantize(Decimal("0.01"))
            if floor > 0 and effective_hourly < floor:
                raise ManualEntryError(
                    f"net effective rate {effective_hourly}/h is below {person}'s "
                    f"declared floor {floor}/h for {required}"
                )

        horizon_days = int(rec.get("horizon_days", 7))
        if horizon_days <= 0:
            raise ManualEntryError("horizon_days must be > 0")

        stddev_raw = rec.get("return_stddev_usd")
        if stddev_raw is None:
            raise ManualEntryError(
                "return_stddev_usd is required for gig work — you may not win the bid or "
                "the client may not pay. State the spread you expect; 0 is not assumed."
            )

        return StrategySpec(
            strategy_key=f"gig:{rec['id']}",
            title=str(rec["title"]),
            scanner=self.name,
            resource_kind=ResourceKind.TIME,
            capital_required_usd=Decimal("0"),
            time_required_hrs=hours,
            expected_return_usd=net,
            return_stddev_usd=Decimal(str(stddev_raw)),
            horizon_days=horizon_days,
            confidence=rec["confidence"],
            person=person,
            jurisdiction=str(rec["jurisdiction"]).upper(),
            provenance=Provenance(
                source_type=SourceType.MANUAL_ENTRY,
                source_ref=f"{rec['source_url']} (manual record {rec['id']})",
                observed_at=rec["observed_at"],
                observed_by=str(rec["observed_by"]),
            ),
            divisible=False,
            expires_at=rec.get("expires_at") or rec["observed_at"] + timedelta(days=7),
            raw={
                "platform": rec.get("platform"),
                "gross_usd": str(gross),
                "platform_fee_pct": str(fee_pct),
                "return_basis": f"{basis}, net of {fee_pct}% platform fee",
                "skills_required": required,
                "client_notes": rec.get("notes", ""),
                # Upwork prohibits auto-submitted proposals; the human bids.
                "proposal_must_be_human_submitted": True,
            },
        )

    # -- UPWORK_API ---------------------------------------------------------
    def _scan_upwork(self, result: ScanResult) -> None:
        """Official Upwork GraphQL API. Never a scraper.

        Requires:
          * ``UPWORK_API_TOKEN`` in the environment (an approved OAuth2 token —
            obtaining one means requesting API access from Upwork and stating
            this use case honestly).
          * an operator-written GraphQL query plus a field mapping, recorded in
            ``data/manual_offers.yaml`` under ``upwork_api_queries``. The query
            is not written for you: what you may request depends on the scopes
            Upwork granted you, and guessing would produce either an error or a
            ToS problem.
        """
        token = os.environ.get(UPWORK_TOKEN_ENV)
        if not token:
            result.warnings.append(
                f"UPWORK_API source is configured but {UPWORK_TOKEN_ENV} is unset. "
                f"Scanner produced nothing. Scraping Upwork is prohibited by their ToS "
                f"(see docs/PLATFORM_TOS.md) so there is no fallback — request official "
                f"API access or use MANUAL_ENTRY."
            )
            return

        try:
            queries = [q for q in load_records("upwork_api_queries") if q.get("enabled")]
        except ManualEntryError as exc:
            result.warnings.append(f"upwork_api_queries unreadable: {exc}")
            return
        if not queries:
            result.warnings.append(
                "UPWORK_API token present but no enabled query configured under "
                "upwork_api_queries. Nothing was requested."
            )
            return

        import httpx

        result.sources_used.append("UPWORK_API")
        for cfg in queries:
            try:
                response = httpx.post(
                    UPWORK_GRAPHQL_URL,
                    json={"query": cfg["query"], "variables": cfg.get("variables", {})},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=30.0,
                )
                response.raise_for_status()
                payload = response.json()
                if payload.get("errors"):
                    raise RuntimeError(f"GraphQL errors: {payload['errors']}")
                node = payload
                for key in cfg["records_path"]:
                    node = node[key]
                for job in node:
                    record = {
                        # Map the API response through the operator's field map so
                        # this adapter makes no assumptions about the schema.
                        mapped: _dig(job, path)
                        for mapped, path in cfg["field_map"].items()
                    }
                    record.setdefault("person", cfg["person"])
                    record.setdefault("jurisdiction", cfg["jurisdiction"])
                    record.setdefault("observed_by", cfg["observed_by"])
                    record.setdefault("observed_at", datetime.now(timezone.utc).isoformat())
                    record.setdefault("platform", "upwork")
                    try:
                        spec = self._spec_from_record(record)
                    except ValueError as exc:  # includes ManualEntryError
                        result.rejected.append(
                            {"id": record.get("id", "<no id>"), "reason": str(exc)}
                        )
                        continue
                    result.specs.append(
                        spec.model_copy(
                            update={
                                "provenance": Provenance(
                                    source_type=SourceType.LIVE_API,
                                    source_ref=(
                                        f"POST {UPWORK_GRAPHQL_URL} query={cfg['id']} "
                                        f"record={record.get('id')}"
                                    ),
                                    observed_at=datetime.now(timezone.utc),
                                    observed_by=str(cfg["observed_by"]),
                                )
                            }
                        )
                    )
            except Exception as exc:
                result.rejected.append(
                    {
                        "id": cfg.get("id", NO_ID),
                        "reason": f"Upwork API call failed ({type(exc).__name__}: {exc}); "
                        f"no substitute data was used",
                    }
                )


def _dig(obj, path):
    """Walk a list/dict path from an operator-supplied field map."""
    if not isinstance(path, (list, tuple)):
        path = [path]
    cur = obj
    for key in path:
        cur = cur[key]
    return cur
