"""Phase 1 — CapitalYieldScanner.

Finds opportunities that consume *capital* and return money: bank sign-up
bonuses, high-yield savings / fixed deposits, staking yields.

Data sources, stated plainly:

``MANUAL_ENTRY`` (implemented, enabled)
    A human sees a real offer and records it in ``data/manual_offers.yaml``
    under ``capital_yield_offers``. This is the only source wired to verified
    data today.

``HTTP_JSON_RATE`` (implemented, disabled by default)
    An operator-configured GET against an endpoint *they* have verified, plus a
    JSON pointer to the rate field and a statement of what the rate means. The
    adapter does no provider-specific guessing — if you cannot describe the
    endpoint precisely enough to configure it, it does not get used.

There is no bank-bonus aggregator API in this codebase, because no free,
non-scraped one that covers Indian or US retail offers has been verified for
this deployment. Rather than mock one, the scanner runs on MANUAL_ENTRY and
reports which sources are inactive.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.models.enums import ResourceKind, SourceType
from app.models.strategy import Provenance, StrategySpec
from app.scanners.base import ScanResult, Scanner
from app.scanners.manual_entry import ManualEntryError, load_records, validate_common

SECTION = "capital_yield_offers"
NO_ID = "<no id>"

# Rate-bearing kinds where the realised return is genuinely uncertain. For these
# the human must state a standard deviation; the scanner will not assume zero.
VARIABLE_RATE_KINDS = frozenset({"STAKING", "LENDING", "MMF"})
FIXED_PAYOUT_KINDS = frozenset({"BANK_BONUS", "SIGNUP_BONUS", "REFERRAL", "FD", "HYSA"})
KNOWN_KINDS = VARIABLE_RATE_KINDS | FIXED_PAYOUT_KINDS

DAYS_PER_YEAR = Decimal("365")


class CapitalYieldScanner(Scanner):
    name = "capital_yield"

    def _scan(self) -> ScanResult:
        result = ScanResult(scanner=self.name)
        configured = tuple(self.settings.sources) if self.settings else ()

        if "MANUAL_ENTRY" in configured:
            self._scan_manual(result)
            result.sources_used.append("MANUAL_ENTRY")

        if "HTTP_JSON_RATE" in configured:
            self._scan_http_json(result)

        for src in configured:
            if src not in ("MANUAL_ENTRY", "HTTP_JSON_RATE"):
                result.warnings.append(
                    f"source {src!r} is named in config but no verified adapter exists; "
                    f"ignored (no data was invented for it)"
                )
        if not configured:
            result.warnings.append(
                "no sources configured for capital_yield; scanner produced nothing"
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
                "no manual capital-yield offers recorded. Add real, observed offers via "
                "POST /admin/manual-offers/capital_yield or by editing "
                "data/manual_offers.yaml — the scanner will not fabricate any."
            )
            return
        for record in records:
            try:
                result.specs.append(self._spec_from_record(record))
            except ValueError as exc:  # includes ManualEntryError
                result.rejected.append({"id": record.get("id", NO_ID), "reason": str(exc)})

    def _spec_from_record(self, record: dict) -> StrategySpec:
        rec = validate_common(record)
        kind = str(rec.get("kind", "")).upper()
        if kind not in KNOWN_KINDS:
            raise ManualEntryError(
                f"kind {kind or '<missing>'!r} is not recognised; expected one of "
                f"{sorted(KNOWN_KINDS)}"
            )

        capital = Decimal(str(rec.get("capital_required_usd", 0)))
        if capital <= 0:
            raise ManualEntryError("capital_required_usd must be > 0 for a capital strategy")

        horizon_days = int(rec.get("horizon_days", 0))
        if horizon_days <= 0:
            raise ManualEntryError("horizon_days must be > 0")

        payout = rec.get("payout_usd")
        apy = rec.get("apy_pct")
        if payout is None and apy is None:
            raise ManualEntryError(
                "state either payout_usd (a fixed bonus you actually saw advertised) or "
                "apy_pct (the posted rate). Neither is inferred."
            )
        if payout is not None and apy is not None:
            raise ManualEntryError("give payout_usd or apy_pct, not both")

        if payout is not None:
            expected = Decimal(str(payout))
            basis = f"fixed payout as advertised: {expected} USD"
        else:
            rate = Decimal(str(apy))
            expected = (
                capital * rate / Decimal("100") * Decimal(horizon_days) / DAYS_PER_YEAR
            ).quantize(Decimal("0.0001"))
            basis = (
                f"{rate}% APY on {capital} USD for {horizon_days}d, simple pro-rata "
                f"(no compounding assumed)"
            )

        stddev_raw = rec.get("return_stddev_usd")
        if kind in VARIABLE_RATE_KINDS and stddev_raw is None:
            raise ManualEntryError(
                f"{kind} returns are variable, so return_stddev_usd is required. State "
                f"the spread you have actually observed; it will not be assumed to be 0."
            )
        stddev = Decimal(str(stddev_raw)) if stddev_raw is not None else Decimal("0")

        divisible = bool(rec.get("divisible", kind in VARIABLE_RATE_KINDS))
        if kind in ("BANK_BONUS", "SIGNUP_BONUS", "REFERRAL") and divisible:
            raise ManualEntryError(
                f"{kind} pays only on meeting the full requirement, so it cannot be "
                f"marked divisible"
            )

        expires_at = rec.get("expires_at")
        if expires_at is None:
            # An offer with no stated end date still goes stale; force a re-check.
            expires_at = rec["observed_at"] + timedelta(days=14)

        return StrategySpec(
            strategy_key=f"{kind.lower()}:{rec['id']}",
            title=str(rec["title"]),
            scanner=self.name,
            resource_kind=ResourceKind.CAPITAL,
            capital_required_usd=capital,
            time_required_hrs=Decimal("0"),
            expected_return_usd=expected,
            return_stddev_usd=stddev,
            horizon_days=horizon_days,
            confidence=rec["confidence"],
            person=str(rec["person"]),
            jurisdiction=str(rec["jurisdiction"]).upper(),
            provenance=Provenance(
                source_type=SourceType.MANUAL_ENTRY,
                source_ref=f"{rec['source_url']} (manual record {rec['id']})",
                observed_at=rec["observed_at"],
                observed_by=str(rec["observed_by"]),
            ),
            divisible=divisible,
            expires_at=expires_at,
            raw={
                "kind": kind,
                "provider": rec.get("provider"),
                "return_basis": basis,
                "notes": rec.get("notes", ""),
                "setup_time_hrs": rec.get("setup_time_hrs"),
            },
        )

    # -- HTTP_JSON_RATE -----------------------------------------------------
    def _scan_http_json(self, result: ScanResult) -> None:
        """Operator-configured live rate endpoints.

        Config shape (in data/manual_offers.yaml, section ``http_json_rate_sources``)::

            http_json_rate_sources:
              - id: my_provider_apr
                url: "https://.../apr"          # verified by the operator
                json_path: ["data", "apr"]      # keys/indices to walk
                rate_unit: "PERCENT_APY"        # PERCENT_APY | FRACTION_APY
                title: "..."
                provider: "..."
                person: person_a
                jurisdiction: IN
                capital_required_usd: 10
                horizon_days: 30
                return_stddev_usd: 0.05         # required: the rate is variable
                confidence: 0.6
                observed_by: person_a            # who verified the endpoint's meaning
                source_url: "https://.../docs"
                enabled: true
        """
        import httpx

        try:
            sources = load_records("http_json_rate_sources")
        except ManualEntryError as exc:
            result.warnings.append(f"http_json_rate_sources unreadable: {exc}")
            return
        active = [s for s in sources if s.get("enabled")]
        if not active:
            result.warnings.append(
                "HTTP_JSON_RATE is listed as a source but no endpoint is configured and "
                "enabled. Configure one you have personally verified; nothing is assumed."
            )
            return

        result.sources_used.append("HTTP_JSON_RATE")
        for cfg in active:
            try:
                response = httpx.get(cfg["url"], timeout=20.0, follow_redirects=True)
                response.raise_for_status()
                payload = response.json()
                value = payload
                for key in cfg["json_path"]:
                    value = value[key]
                rate = Decimal(str(value))
                if str(cfg.get("rate_unit", "PERCENT_APY")).upper() == "FRACTION_APY":
                    rate *= Decimal("100")
                capital = Decimal(str(cfg["capital_required_usd"]))
                horizon = int(cfg["horizon_days"])
                stddev = Decimal(str(cfg["return_stddev_usd"]))
                expected = (
                    capital * rate / Decimal("100") * Decimal(horizon) / DAYS_PER_YEAR
                ).quantize(Decimal("0.0001"))
                result.specs.append(
                    StrategySpec(
                        strategy_key=f"live_rate:{cfg['id']}",
                        title=str(cfg["title"]),
                        scanner=self.name,
                        resource_kind=ResourceKind.CAPITAL,
                        capital_required_usd=capital,
                        expected_return_usd=expected,
                        return_stddev_usd=stddev,
                        horizon_days=horizon,
                        confidence=float(cfg["confidence"]),
                        person=str(cfg["person"]),
                        jurisdiction=str(cfg["jurisdiction"]).upper(),
                        provenance=Provenance(
                            source_type=SourceType.LIVE_API,
                            source_ref=f"GET {cfg['url']} -> {'/'.join(map(str, cfg['json_path']))}={value}",
                            observed_at=datetime.now(timezone.utc),
                            observed_by=str(cfg["observed_by"]),
                        ),
                        divisible=True,
                        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                        raw={
                            "provider": cfg.get("provider"),
                            "observed_rate_pct": str(rate),
                            "return_basis": f"live {rate}% APY pro-rata over {horizon}d",
                        },
                    )
                )
            except Exception as exc:  # network, shape, or config error
                result.rejected.append(
                    {
                        "id": cfg.get("id", NO_ID),
                        "reason": f"live rate fetch failed ({type(exc).__name__}: {exc}); "
                        f"no substitute value was used",
                    }
                )
