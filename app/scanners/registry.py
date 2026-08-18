"""Scanner registry — the only place scanners are instantiated."""

from __future__ import annotations

from decimal import Decimal

from app.config import AppConfig
from app.scanners.arbitrage import ArbitrageScanner
from app.scanners.base import ScanResult, Scanner
from app.scanners.capital_yield import CapitalYieldScanner
from app.scanners.time_labor import TimeLaborScanner


def build_scanners(
    config: AppConfig, deployable_capital_usd: Decimal | None = None
) -> list[Scanner]:
    return [
        CapitalYieldScanner(config),
        TimeLaborScanner(config),
        ArbitrageScanner(config, deployable_capital_usd=deployable_capital_usd),
    ]


def run_all(
    config: AppConfig, deployable_capital_usd: Decimal | None = None
) -> list[ScanResult]:
    return [s.scan() for s in build_scanners(config, deployable_capital_usd)]
