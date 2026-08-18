"""Encryption of identity secrets at rest.

PAN numbers and bank references are personally identifying and must never sit
in plaintext in the database, in config files, or in logs. They are encrypted
with Fernet (AES-128-CBC + HMAC-SHA256) under a key that never touches disk.

The key is read from ``AGENT_SECRET_KEY``, or — when that is unset — from the SSM
parameter named in ``AGENT_SECRET_KEY_SSM_PARAM``. That second path is how
production gets the key without it appearing in an env file or a task definition.

Generate a key once and store it in Parameter Store as a SecureString:

    python -m app.crypto --generate-key
"""

from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken

SECRET_KEY_ENV = "AGENT_SECRET_KEY"
SECRET_KEY_SSM_ENV = "AGENT_SECRET_KEY_SSM_PARAM"


class CryptoError(RuntimeError):
    pass


def generate_key() -> str:
    return Fernet.generate_key().decode()


def _key_material() -> tuple[str | None, list[str]]:
    """(key, attempts). Env first, then SSM. Never logs the key itself."""
    from app.secret_sources import resolve

    chain = []
    if os.environ.get(SECRET_KEY_ENV):
        chain.append(f"ENV:{SECRET_KEY_ENV}")
    ssm_param = os.environ.get(SECRET_KEY_SSM_ENV)
    if ssm_param:
        chain.append(f"SSM:{ssm_param}")
    if not chain:
        return None, [
            f"{SECRET_KEY_ENV} is not set and {SECRET_KEY_SSM_ENV} names no parameter"
        ]
    resolution = resolve("|".join(chain))
    return resolution.value, resolution.attempts


def _fernet() -> Fernet:
    raw, attempts = _key_material()
    if not raw:
        raise CryptoError(
            f"no encryption key available ({'; '.join(attempts)}). Secrets cannot be "
            f"encrypted or decrypted. Generate one with: python -m app.crypto "
            f"--generate-key"
        )
    try:
        return Fernet(raw.encode())
    except (ValueError, TypeError) as exc:  # malformed key material
        raise CryptoError(f"the resolved encryption key is not a valid Fernet key: {exc}") from exc


def encrypt(plaintext: str) -> str:
    if plaintext is None:
        raise CryptoError("refusing to encrypt None")
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise CryptoError(
            "ciphertext could not be decrypted — AGENT_SECRET_KEY has probably "
            "changed since this row was written"
        ) from exc


def last4(value: str) -> str:
    """Non-sensitive tail used for human-readable display and audit matching."""
    cleaned = "".join(ch for ch in value if ch.isalnum())
    return cleaned[-4:] if len(cleaned) >= 4 else cleaned


def redact(value: str | None) -> str:
    """Render a secret for logs. Never returns more than the last 4 characters."""
    if not value:
        return "<unset>"
    return f"****{last4(value)}"


if __name__ == "__main__":  # pragma: no cover - operator utility
    import argparse

    parser = argparse.ArgumentParser(description="identity secret key utility")
    parser.add_argument("--generate-key", action="store_true")
    args = parser.parse_args()
    if args.generate_key:
        print(generate_key())
    else:
        parser.print_help()
