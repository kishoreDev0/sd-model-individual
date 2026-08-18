"""Configuration loader.

Rules enforced here:

* Secrets never live in the YAML. A value is a *reference*: a ``|``-separated
  chain of ``ENV:NAME`` and ``SSM:/path`` sources tried in order (see
  app/secret_sources.py). One config file therefore serves dev (env vars) and
  prod (Parameter Store) with nothing duplicated. If every source in the chain
  fails, the field is left unset and recorded in
  :attr:`AppConfig.missing_secrets` — it is never given a placeholder.
* A config with missing secrets can still be loaded (so ``/health`` reports the
  problem instead of the process dying silently), but
  :meth:`AppConfig.assert_ready_for_execution` raises, and the execution engine
  calls it before every live action.
* Money is Decimal. Nothing here is a float.
"""

from __future__ import annotations

import os
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.models.identity import IdentityMap, PersonIdentity
from app.secret_sources import Resolution, is_reference, resolve

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "agent.yaml"


class ConfigError(RuntimeError):
    pass


def _resolve(
    value, missing: list[str], audit: list[dict] | None = None
) -> str | None:
    """Resolve a secret reference. Returns None (and records why) on failure."""
    if not is_reference(value):
        return value
    resolution: Resolution = resolve(value)
    if audit is not None:
        audit.append(resolution.audit())
    if not resolution.ok:
        missing.append(value)
        return None
    return resolution.value


class AgentSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    hard_deadline: datetime
    minimum_capital_floor_usd: Decimal = Field(ge=0)
    max_weekly_time_hrs: Decimal = Field(ge=0)
    risk_aversion_lambda: float = Field(ge=0)
    no_viable_strategy_weeks: int = Field(default=4, ge=1)

    @field_validator("hard_deadline")
    @classmethod
    def _tz_aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ConfigError("agent.hard_deadline must carry a timezone offset")
        return v


class TimePoolSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    weekly_hrs: Decimal = Field(ge=0)
    per_person_hrs: dict[str, Decimal]


class CapitalPoolSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    starting_usd: Decimal = Field(ge=0)
    reserved_for_taxes_pct: Decimal = Field(ge=0, le=1)


class LegalSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    jurisdictions: tuple[str, ...]
    require_human_review_on: tuple[str, ...]


class ScannerSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    min_confidence: float = Field(default=0.0, ge=0, le=1)
    platforms: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    min_capital_usd: Decimal = Decimal("0")
    # Human-authored skills graph: person -> [{skill, min_hourly_usd, proficiency}]
    skills: dict[str, tuple[dict, ...]] = Field(default_factory=dict)


class StagingSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_first_deployment_usd: Decimal = Field(ge=0)
    require_human_approval: bool = True


class ProductionSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_position_usd: Decimal = Field(ge=0)
    daily_loss_cap_usd: Decimal = Field(ge=0)
    kill_switch_enabled: bool = True


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    staging: StagingSettings
    production: ProductionSettings


class OrchestratorSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    mandatory_approval_weeks: int = Field(default=4, ge=0)
    approve_every_execution: bool = True


class TaxSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    reviewed_by_professional: bool = False
    default_rate_pct_by_jurisdiction: dict[str, Decimal] = Field(default_factory=dict)


class AppConfig(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    agent: AgentSettings
    capital_pool: CapitalPoolSettings
    time_pool: TimePoolSettings
    identity: IdentityMap
    legal: LegalSettings
    scanners: dict[str, ScannerSettings]
    execution: ExecutionSettings
    orchestrator: OrchestratorSettings
    tax: TaxSettings
    missing_secrets: tuple[str, ...] = ()
    # Per-reference record of which source won and which ones failed. Contains no
    # secret values — safe for /health and audit output.
    secret_audit: tuple[dict, ...] = ()
    source_path: str = ""

    # -- readiness ---------------------------------------------------------
    def is_ready_for_execution(self) -> bool:
        return not self.missing_secrets and all(
            p.has_payout_route() for p in self.identity.people if p.active
        )

    def assert_ready_for_execution(self) -> None:
        """Called before any live money movement."""
        if self.missing_secrets:
            detail = "; ".join(
                f"{entry['ref']} ({', '.join(entry['attempts'])})"
                for entry in self.secret_audit
                if not entry["resolved"]
            )
            raise ConfigError(
                "cannot execute: these secret references did not resolve -> "
                + (detail or ", ".join(sorted(set(self.missing_secrets))))
            )
        for person in self.identity.people:
            if person.active and not person.has_payout_route():
                raise ConfigError(
                    f"cannot execute: {person.name} has no PAN and/or bank reference, "
                    f"so gains could not be attributed or paid out"
                )

    def scanner(self, name: str) -> ScannerSettings:
        try:
            return self.scanners[name]
        except KeyError as exc:
            raise ConfigError(f"no scanner block named {name!r} in config") from exc

    def requires_human_review(self, legal_status: str) -> bool:
        return legal_status in self.legal.require_human_review_on

    def public_dict(self) -> dict:
        """Config rendered for API/audit output. Contains no secret material."""
        return {
            "agent": {
                "hard_deadline": self.agent.hard_deadline.isoformat(),
                "minimum_capital_floor_usd": str(self.agent.minimum_capital_floor_usd),
                "max_weekly_time_hrs": str(self.agent.max_weekly_time_hrs),
                "risk_aversion_lambda": self.agent.risk_aversion_lambda,
                "no_viable_strategy_weeks": self.agent.no_viable_strategy_weeks,
            },
            "capital_pool": {
                "starting_usd": str(self.capital_pool.starting_usd),
                "reserved_for_taxes_pct": str(self.capital_pool.reserved_for_taxes_pct),
            },
            "time_pool": {
                "weekly_hrs": str(self.time_pool.weekly_hrs),
                "per_person_hrs": {
                    k: str(v) for k, v in self.time_pool.per_person_hrs.items()
                },
            },
            "people": self.identity.public_list(),
            "legal": {
                "jurisdictions": list(self.legal.jurisdictions),
                "require_human_review_on": list(self.legal.require_human_review_on),
            },
            "scanners": {
                name: {
                    "enabled": s.enabled,
                    "min_confidence": s.min_confidence,
                    "sources": list(s.sources),
                    "platforms": list(s.platforms),
                }
                for name, s in self.scanners.items()
            },
            "execution": {
                "max_first_deployment_usd": str(
                    self.execution.staging.max_first_deployment_usd
                ),
                "require_human_approval": self.execution.staging.require_human_approval,
                "max_position_usd": str(self.execution.production.max_position_usd),
                "daily_loss_cap_usd": str(self.execution.production.daily_loss_cap_usd),
                "kill_switch_enabled": self.execution.production.kill_switch_enabled,
            },
            "orchestrator": {
                "mandatory_approval_weeks": self.orchestrator.mandatory_approval_weeks,
                "approve_every_execution": self.orchestrator.approve_every_execution,
            },
            "tax": {
                "reviewed_by_professional": self.tax.reviewed_by_professional,
                "disclaimer": TAX_DISCLAIMER,
            },
            "missing_secrets": list(self.missing_secrets),
            "secret_sources": list(self.secret_audit),
            "ready_for_execution": self.is_ready_for_execution(),
            **environment_summary(),
        }


def environment_summary() -> dict:
    """Imported lazily to keep app.config free of database imports."""
    from app.environment import describe

    return describe()


TAX_DISCLAIMER = (
    "FIRST-PASS ESTIMATE ONLY. Generated by software, not by a tax professional. "
    "Every figure must be reviewed by a qualified CA/accountant before it is used "
    "for any filing, payment or decision."
)

LEGAL_DISCLAIMER = (
    "FIRST-PASS CLASSIFICATION ONLY. This is not legal advice and carries no "
    "professional judgement. A qualified lawyer must review any strategy before "
    "real money moves."
)


def load_config(path: str | Path | None = None) -> AppConfig:
    path = Path(path or os.environ.get("AGENT_CONFIG", DEFAULT_CONFIG_PATH))
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    missing: list[str] = []
    audit: list[dict] = []

    # -- people ------------------------------------------------------------
    time_block = raw.get("time_pool", {}) or {}
    personas_raw = (raw.get("capital_pool", {}) or {}).get("personas", []) or []
    if not personas_raw:
        raise ConfigError("capital_pool.personas is empty; no actor could be attributed")

    people: list[PersonIdentity] = []
    per_person_hrs: dict[str, Decimal] = {}
    for entry in personas_raw:
        name = entry["name"]
        hrs = Decimal(str(time_block.get(f"{name}_hrs", 0)))
        per_person_hrs[name] = hrs
        pan = _resolve(entry.get("pan"), missing, audit)
        bank = _resolve(entry.get("bank"), missing, audit)
        people.append(
            PersonIdentity(
                name=name,
                jurisdiction=entry["jurisdiction"],
                pan=SecretStr(pan) if pan else None,
                bank=SecretStr(bank) if bank else None,
                weekly_hours=hrs,
                active=bool(entry.get("active", True)),
            )
        )
    identity = IdentityMap(people=tuple(people))

    # -- scanners ----------------------------------------------------------
    scanners: dict[str, ScannerSettings] = {}
    for name, block in (raw.get("scanners", {}) or {}).items():
        block = dict(block or {})
        for key in ("platforms", "sources"):
            if key in block and block[key] is not None:
                block[key] = tuple(block[key])
        if "min_capital_usd" in block:
            block["min_capital_usd"] = Decimal(str(block["min_capital_usd"]))
        if block.get("skills"):
            block["skills"] = {
                person: tuple(entries or ())
                for person, entries in block["skills"].items()
            }
        scanners[name] = ScannerSettings(**block)

    agent_block = dict(raw.get("agent", {}) or {})
    capital_block = dict(raw.get("capital_pool", {}) or {})
    capital_block.pop("personas", None)
    legal_block = dict(raw.get("legal", {}) or {})
    legal_block["jurisdictions"] = tuple(legal_block.get("jurisdictions", ()))
    legal_block["require_human_review_on"] = tuple(
        legal_block.get("require_human_review_on", ())
    )

    exec_block = raw.get("execution", {}) or {}
    tax_block = dict(raw.get("tax", {}) or {})
    if "default_rate_pct_by_jurisdiction" in tax_block:
        tax_block["default_rate_pct_by_jurisdiction"] = {
            k: Decimal(str(v))
            for k, v in (tax_block["default_rate_pct_by_jurisdiction"] or {}).items()
        }

    config = AppConfig(
        agent=AgentSettings(**agent_block),
        capital_pool=CapitalPoolSettings(**capital_block),
        time_pool=TimePoolSettings(
            weekly_hrs=Decimal(str(time_block.get("weekly_hrs", 0))),
            per_person_hrs=per_person_hrs,
        ),
        identity=identity,
        legal=LegalSettings(**legal_block),
        scanners=scanners,
        execution=ExecutionSettings(
            staging=StagingSettings(**(exec_block.get("staging", {}) or {})),
            production=ProductionSettings(**(exec_block.get("production", {}) or {})),
        ),
        orchestrator=OrchestratorSettings(**(raw.get("orchestrator", {}) or {})),
        tax=TaxSettings(**tax_block),
        missing_secrets=tuple(missing),
        secret_audit=tuple(audit),
        source_path=str(path),
    )

    # Sanity: per-person hours must not exceed the declared pool.
    total = sum(per_person_hrs.values(), Decimal("0"))
    if total > config.time_pool.weekly_hrs:
        raise ConfigError(
            f"per-person hours total {total} exceeds time_pool.weekly_hrs "
            f"{config.time_pool.weekly_hrs}"
        )
    if config.agent.max_weekly_time_hrs < total:
        raise ConfigError(
            f"agent.max_weekly_time_hrs {config.agent.max_weekly_time_hrs} is below "
            f"the sum of per-person hours {total}"
        )
    return config


@lru_cache(maxsize=1)
def get_config() -> AppConfig:
    return load_config()


def reload_config() -> AppConfig:
    get_config.cache_clear()
    return get_config()
