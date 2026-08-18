"""Scanner interface.

A scanner turns a *real observation* into StrategySpec objects. Two hard rules:

1. If a scanner has no working real data source, it returns
   ``ScanResult(specs=[], disabled_reason=...)``. It does not invent offers.
2. Every spec it emits carries a Provenance naming the source and the human who
   observed it.

There is intentionally no ``simulate()`` hook anywhere in this package.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field

from app.config import AppConfig
from app.models.strategy import StrategySpec


@dataclass
class ScanResult:
    scanner: str
    specs: list[StrategySpec] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    disabled_reason: str | None = None
    sources_used: list[str] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)

    @property
    def ran(self) -> bool:
        return self.disabled_reason is None

    def summary(self) -> dict:
        return {
            "scanner": self.scanner,
            "ran": self.ran,
            "disabled_reason": self.disabled_reason,
            "found": len(self.specs),
            "sources_used": self.sources_used,
            "warnings": self.warnings,
            "rejected": self.rejected,
        }


class Scanner(abc.ABC):
    name: str = "unnamed"

    def __init__(self, config: AppConfig):
        self.config = config
        self.settings = config.scanners.get(self.name)

    # -- gating ------------------------------------------------------------
    def preflight(self) -> str | None:
        """Return a reason the scanner must not run, or None."""
        if self.settings is None:
            return f"no config block for scanner {self.name!r}"
        if not self.settings.enabled:
            return f"{self.name} is disabled in config"
        return None

    def scan(self) -> ScanResult:
        reason = self.preflight()
        if reason:
            return ScanResult(scanner=self.name, disabled_reason=reason)
        return self._scan()

    @abc.abstractmethod
    def _scan(self) -> ScanResult: ...

    # -- shared filtering --------------------------------------------------
    def filter_by_confidence(self, result: ScanResult) -> ScanResult:
        floor = self.settings.min_confidence if self.settings else 0.0
        kept: list[StrategySpec] = []
        for spec in result.specs:
            if spec.confidence < floor:
                result.rejected.append(
                    {
                        "strategy_key": spec.strategy_key,
                        "reason": f"confidence {spec.confidence} below min_confidence {floor}",
                    }
                )
            elif spec.is_expired():
                result.rejected.append(
                    {"strategy_key": spec.strategy_key, "reason": "offer already expired"}
                )
            else:
                kept.append(spec)
        result.specs = kept
        return result

    def attributable(self, result: ScanResult) -> ScanResult:
        """Drop anything not tied to a known, active person."""
        kept: list[StrategySpec] = []
        for spec in result.specs:
            try:
                self.config.identity.require_active(spec.person)
            except (KeyError, ValueError) as exc:
                result.rejected.append(
                    {"strategy_key": spec.strategy_key, "reason": str(exc)}
                )
                continue
            kept.append(spec)
        result.specs = kept
        return result
