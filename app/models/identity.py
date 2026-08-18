"""Identity models.

Every strategy, execution step, capital movement, hour logged and tax event in
this system is attributed to exactly one person. There is no "the agent" actor
and no shared/anonymous account: an action that cannot name a person is an
error, not a default.
"""

from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

PERSON_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
# Indian PAN: 5 letters, 4 digits, 1 letter. Format check only — this does not
# verify the PAN exists or belongs to the person.
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


class PersonIdentity(BaseModel):
    """One real human. Secrets are SecretStr so they cannot leak via repr()."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="stable key, e.g. 'person_a'")
    jurisdiction: str = Field(min_length=2, max_length=2, description="ISO-3166 alpha-2")
    pan: SecretStr | None = Field(
        default=None, description="tax identifier; sourced from env, never config"
    )
    bank: SecretStr | None = Field(
        default=None, description="bank account reference/token; sourced from env"
    )
    weekly_hours: Decimal = Field(default=Decimal("0"), ge=0)
    active: bool = True

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not PERSON_KEY_RE.match(v):
            raise ValueError(
                f"person key {v!r} must be lowercase snake_case, 3-32 chars"
            )
        return v

    @field_validator("jurisdiction")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _check_pan_format(self) -> "PersonIdentity":
        if self.jurisdiction == "IN" and self.pan is not None:
            value = self.pan.get_secret_value()
            if not PAN_RE.match(value.upper()):
                # Message deliberately omits the value itself.
                raise ValueError(
                    f"PAN for {self.name} is not in the AAAAA9999A format expected "
                    f"for jurisdiction IN"
                )
        return self

    def has_payout_route(self) -> bool:
        """True only when we can actually attribute and pay out to this person."""
        return self.pan is not None and self.bank is not None

    def public_dict(self) -> dict:
        """Safe for logs, API responses and audit files."""
        from app.crypto import last4

        return {
            "name": self.name,
            "jurisdiction": self.jurisdiction,
            "pan_last4": last4(self.pan.get_secret_value()) if self.pan else None,
            "bank_last4": last4(self.bank.get_secret_value()) if self.bank else None,
            "weekly_hours": str(self.weekly_hours),
            "active": self.active,
        }


class IdentityMap(BaseModel):
    """The complete roster. Lookups are strict — unknown person keys raise."""

    model_config = ConfigDict(frozen=True)

    people: tuple[PersonIdentity, ...]

    @model_validator(mode="after")
    def _unique_names(self) -> "IdentityMap":
        names = [p.name for p in self.people]
        if len(names) != len(set(names)):
            raise ValueError("duplicate person keys in identity map")
        if not names:
            raise ValueError("identity map must contain at least one person")
        return self

    def get(self, person: str) -> PersonIdentity:
        for p in self.people:
            if p.name == person:
                return p
        raise KeyError(
            f"unknown person {person!r}; every action must be attributed to one of "
            f"{[p.name for p in self.people]}"
        )

    def require_active(self, person: str) -> PersonIdentity:
        identity = self.get(person)
        if not identity.active:
            raise ValueError(f"person {person!r} is deactivated and cannot act")
        return identity

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.people)

    def public_list(self) -> list[dict]:
        return [p.public_dict() for p in self.people]
