"""Resolving a secret reference to a value.

A reference in ``config/agent.yaml`` is a ``|``-separated chain of sources tried
in order:

    pan: "ENV:PAN_A|SSM:/income-agent/prod/pan_a"

* ``ENV:NAME``  — process environment. Used in dev and for local runs.
* ``SSM:/path`` — AWS Systems Manager Parameter Store, decrypted.

The chain is what lets **one** config file serve both environments: dev sets
``PAN_A`` in its env and never reaches SSM; prod sets no such variable, so the
chain falls through to Parameter Store. No duplicated config, nothing to drift.

If every source in a chain fails, the field is left **unset** and the reference
is recorded in ``AppConfig.missing_secrets``. It is never given a placeholder,
and a resolution failure never raises at import time — ``/health`` reports it and
execution is blocked.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache

ENV_PREFIX = "ENV:"
SSM_PREFIX = "SSM:"
CHAIN_SEPARATOR = "|"


@dataclass
class Resolution:
    """Outcome of resolving one reference. Never carries the value into logs."""

    ref: str
    value: str | None = None
    source: str | None = None  # e.g. "ENV:PAN_A" or "SSM:/path"
    attempts: list[str] = field(default_factory=list)  # human-readable failures

    @property
    def ok(self) -> bool:
        return self.value is not None

    def audit(self) -> dict:
        """Safe to log: says where the value came from, never what it is."""
        return {
            "ref": self.ref,
            "resolved": self.ok,
            "source": self.source,
            "attempts": self.attempts,
        }


def is_reference(value) -> bool:
    return isinstance(value, str) and (
        value.startswith(ENV_PREFIX) or value.startswith(SSM_PREFIX)
    )


def _from_env(name: str) -> tuple[str | None, str | None]:
    value = os.environ.get(name)
    if value is None:
        return None, f"ENV:{name} is not set"
    if value == "":
        return None, f"ENV:{name} is set but empty"
    return value, None


@lru_cache(maxsize=1)
def _ssm_client():
    """Lazily built so dev and tests never need boto3 or AWS credentials."""
    import boto3

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    return boto3.client("ssm", region_name=region) if region else boto3.client("ssm")


def _from_ssm(path: str) -> tuple[str | None, str | None]:
    try:
        client = _ssm_client()
    except ImportError:
        return None, f"SSM:{path} unavailable — boto3 is not installed"
    except Exception as exc:  # no region, no credentials, etc.
        return None, f"SSM:{path} client could not be built ({type(exc).__name__}: {exc})"
    try:
        response = client.get_parameter(Name=path, WithDecryption=True)
    except Exception as exc:
        # ParameterNotFound, AccessDeniedException, KMS failures — all reported,
        # none fatal, and the message deliberately carries no parameter value.
        return None, f"SSM:{path} lookup failed ({type(exc).__name__})"
    value = (response.get("Parameter") or {}).get("Value")
    if not value:
        return None, f"SSM:{path} resolved to an empty value"
    return value, None


def resolve(ref: str) -> Resolution:
    """Try each source in the chain, left to right, and stop at the first hit."""
    result = Resolution(ref=ref)
    for part in (p.strip() for p in ref.split(CHAIN_SEPARATOR) if p.strip()):
        if part.startswith(ENV_PREFIX):
            value, problem = _from_env(part[len(ENV_PREFIX) :])
        elif part.startswith(SSM_PREFIX):
            value, problem = _from_ssm(part[len(SSM_PREFIX) :])
        else:
            result.attempts.append(
                f"{part!r} is not a recognised source; expected ENV: or SSM:"
            )
            continue
        if value is not None:
            result.value = value
            result.source = part
            return result
        result.attempts.append(problem or f"{part} failed")
    return result


def reset_cache() -> None:
    """Drop the cached SSM client (credential rotation, tests)."""
    clear = getattr(_ssm_client, "cache_clear", None)
    if clear is not None:  # absent when a test has substituted the factory
        clear()
