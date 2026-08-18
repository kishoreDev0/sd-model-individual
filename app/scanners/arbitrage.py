"""ArbitrageScanner — deliberately inert.

Config ships ``enabled: false`` with ``min_capital_usd: 50``, and starting
capital is $10. Two independent gates keep it off:

1. ``Scanner.preflight`` refuses to run a disabled scanner.
2. Even when enabled, :meth:`preflight` here refuses until *deployable* capital
   actually exceeds ``min_capital_usd`` — measured from the capital ledger, not
   from the config's starting figure.

No data source is implemented. Real arbitrage needs simultaneous, low-latency
quotes from at least two venues you hold funded accounts on; at $10 of capital
that does not exist, and inventing quote data would be exactly the failure mode
this project forbids. When you have the accounts, add an adapter here whose
prices come from those venues' own APIs.
"""

from __future__ import annotations

from decimal import Decimal

from app.scanners.base import ScanResult, Scanner


class ArbitrageScanner(Scanner):
    name = "arbitrage"

    def __init__(self, config, deployable_capital_usd: Decimal | None = None):
        super().__init__(config)
        self.deployable_capital_usd = deployable_capital_usd

    def preflight(self) -> str | None:
        base = super().preflight()
        if base:
            return base
        floor = self.settings.min_capital_usd
        if self.deployable_capital_usd is None:
            return (
                f"{self.name} cannot run without a measured deployable-capital figure "
                f"from the ledger (required > {floor} USD)"
            )
        if self.deployable_capital_usd <= floor:
            return (
                f"{self.name} requires deployable capital > {floor} USD; ledger shows "
                f"{self.deployable_capital_usd} USD"
            )
        return None

    def _scan(self) -> ScanResult:
        return ScanResult(
            scanner=self.name,
            disabled_reason=(
                "no arbitrage data source is implemented. Add an adapter that reads "
                "quotes from venues you actually hold funded accounts on; this scanner "
                "will not emit strategies from anything else."
            ),
        )
