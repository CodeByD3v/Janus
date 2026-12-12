"""Encrypted storage helpers for sensitive per-debate credentials."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from backend.runtime.config import settings


def _fernet() -> MultiFernet:
    active_key = settings.BYOK_ENCRYPTION_KEY
    if not active_key:
        raise RuntimeError(
            "BYOK_ENCRYPTION_KEY must be configured before accepting request-level BYOK keys"
        )
    try:
        previous = [key.strip() for key in settings.BYOK_PREVIOUS_ENCRYPTION_KEYS.split(",") if key.strip()]
        return MultiFernet([Fernet(key.encode("ascii")) for key in (active_key, *previous)])
    except (ValueError, TypeError) as exc:
        raise RuntimeError("BYOK_ENCRYPTION_KEY must be a valid Fernet key") from exc


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str | None) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise RuntimeError("Stored BYOK credential could not be decrypted") from exc
