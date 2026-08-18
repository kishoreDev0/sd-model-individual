"""Encrypted-at-rest store for provider API keys.

Why this exists: "revoke all API keys" has to mean something concrete and
testable. Keys live here as Fernet ciphertext under ``AGENT_SECRET_KEY``, and
:meth:`SecretsStore.revoke_all` genuinely destroys the ciphertext so this process
can no longer authenticate anywhere.

What it cannot do: revoke a key *on the provider's side*. Only the provider can
do that, through their console or API. So every revocation also emits a
per-provider checklist item that a human must complete, and the kill switch
reports the action as ``PARTIAL`` until those are confirmed. Claiming otherwise
would be the kind of comfortable lie this system is built to avoid.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.crypto import decrypt, encrypt, redact

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "secrets.json"


@dataclass(frozen=True)
class SecretRecord:
    name: str
    provider: str
    revocation_url: str
    created_at: str
    revoked_at: str | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


class SecretsStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.environ.get("AGENT_SECRETS_PATH", DEFAULT_PATH))

    # -- io -----------------------------------------------------------------
    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "secrets": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        if os.name != "nt":  # best-effort tightening on POSIX
            os.chmod(self.path, 0o600)

    # -- api ----------------------------------------------------------------
    def put(
        self, name: str, value: str, *, provider: str, revocation_url: str
    ) -> SecretRecord:
        if not revocation_url:
            raise ValueError(
                f"a revocation_url is mandatory for {name!r}: the kill switch must be "
                f"able to tell a human exactly where to go to kill this key"
            )
        data = self._read()
        data["secrets"][name] = {
            "ciphertext": encrypt(value),
            "provider": provider,
            "revocation_url": revocation_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "revoked_at": None,
        }
        self._write(data)
        return self.describe(name)

    def get(self, name: str) -> str:
        data = self._read()
        entry = data["secrets"].get(name)
        if entry is None:
            raise KeyError(f"no secret named {name!r}")
        if entry.get("revoked_at"):
            raise PermissionError(
                f"secret {name!r} was revoked at {entry['revoked_at']} and cannot be used"
            )
        return decrypt(entry["ciphertext"])

    def describe(self, name: str) -> SecretRecord:
        entry = self._read()["secrets"][name]
        return SecretRecord(
            name=name,
            provider=entry["provider"],
            revocation_url=entry["revocation_url"],
            created_at=entry["created_at"],
            revoked_at=entry.get("revoked_at"),
        )

    def list(self) -> list[SecretRecord]:
        return [self.describe(name) for name in self._read()["secrets"]]

    def active(self) -> list[SecretRecord]:
        return [r for r in self.list() if r.active]

    def revoke(self, name: str) -> SecretRecord:
        """Destroy the local ciphertext for one key."""
        data = self._read()
        entry = data["secrets"].get(name)
        if entry is None:
            raise KeyError(f"no secret named {name!r}")
        entry["ciphertext"] = ""  # unrecoverable from here on
        entry["revoked_at"] = datetime.now(timezone.utc).isoformat()
        self._write(data)
        return self.describe(name)

    def revoke_all(self) -> list[SecretRecord]:
        return [self.revoke(r.name) for r in self.active()]

    def audit(self) -> list[dict]:
        return [
            {
                "name": r.name,
                "provider": r.provider,
                "active": r.active,
                "revoked_at": r.revoked_at,
                "revocation_url": r.revocation_url,
                "value": redact(None),  # never rendered, even redacted
            }
            for r in self.list()
        ]
