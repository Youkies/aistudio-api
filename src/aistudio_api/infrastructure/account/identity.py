"""Opaque account identity shared by enrollment and browser verification."""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
from pathlib import Path


ACCOUNT_HMAC_DOMAIN = b"playground.account-id.v1\x00"
_IDENTITY_MARKER_DOMAIN = b"playground.identity-key-marker.v1\x00"


class InvalidAccountIdentity(ValueError):
    """An email or identity key cannot form the managed-account contract."""


def canonicalize_google_email(value: object) -> str:
    """Normalize an address exactly as the managed account ID contract does."""

    if not isinstance(value, str):
        raise InvalidAccountIdentity("account identity is invalid")
    normalized = value.strip().casefold()
    if (
        not normalized
        or len(normalized.encode("utf-8")) > 320
        or normalized.count("@") != 1
        or any(character.isspace() for character in normalized)
    ):
        raise InvalidAccountIdentity("account identity is invalid")
    local, domain = normalized.rsplit("@", 1)
    if not local or not domain:
        raise InvalidAccountIdentity("account identity is invalid")
    if domain in {"gmail.com", "googlemail.com"}:
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    if not local:
        raise InvalidAccountIdentity("account identity is invalid")
    return f"{local}@{domain}"


def derive_managed_account_id(email: object, identity_key: object) -> str:
    """Return a stable HMAC ID without retaining or exposing the email."""

    if not isinstance(identity_key, bytes) or len(identity_key) != 32:
        raise InvalidAccountIdentity("account identity key is invalid")
    normalized = canonicalize_google_email(email)
    digest = hmac.new(
        identity_key,
        ACCOUNT_HMAC_DOMAIN + normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"acc_{digest}"


def ensure_identity_key_marker(
    path: Path,
    identity_key: object,
    *,
    accounts_dir: Path | None = None,
) -> None:
    """Initialize or verify a non-secret persistent key-identity marker.

    Managed account IDs cannot be migrated after an accidental key rotation.
    Binding a keyed fingerprint to the persistent volume makes a mismatch a
    startup failure instead of silently making every profile look invalid.
    """

    if not isinstance(identity_key, bytes) or len(identity_key) != 32:
        raise InvalidAccountIdentity("account identity key is invalid")
    marker_path = Path(path)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    fingerprint = hmac.new(
        identity_key,
        _IDENTITY_MARKER_DOMAIN,
        hashlib.sha256,
    ).hexdigest()
    payload = f"v1:{fingerprint}\n".encode("ascii")
    try:
        marker_present = marker_path.lstat() is not None
    except FileNotFoundError:
        marker_present = False
    except OSError:
        raise InvalidAccountIdentity(
            "account identity key marker could not be inspected"
        ) from None
    if not marker_present and accounts_dir is not None:
        managed_root = Path(accounts_dir)
        try:
            if (
                managed_root.is_symlink()
                or not managed_root.is_dir()
                or any(managed_root.iterdir())
            ):
                raise InvalidAccountIdentity(
                    "account identity marker is missing for existing managed data"
                )
        except InvalidAccountIdentity:
            raise
        except OSError:
            raise InvalidAccountIdentity(
                "account identity marker could not be verified"
            ) from None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(marker_path, flags, 0o600)
    except FileExistsError:
        read_flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            read_flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(marker_path, read_flags)
            try:
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 256:
                    raise InvalidAccountIdentity(
                        "account identity key marker is invalid"
                    )
                existing = os.read(descriptor, 257)
            finally:
                os.close(descriptor)
        except InvalidAccountIdentity:
            raise
        except OSError:
            raise InvalidAccountIdentity(
                "account identity key marker is invalid"
            ) from None
        if not hmac.compare_digest(existing, payload):
            raise InvalidAccountIdentity(
                "account identity key does not match persistent data"
            )
        return
    except OSError:
        raise InvalidAccountIdentity(
            "account identity key marker could not be initialized"
        ) from None

    try:
        offset = 0
        while offset < len(payload):
            offset += os.write(descriptor, payload[offset:])
        os.fchmod(descriptor, 0o600)
        os.fsync(descriptor)
    except BaseException:
        try:
            marker_path.unlink()
        except OSError:
            pass
        raise
    finally:
        os.close(descriptor)
    directory_descriptor: int | None = None
    try:
        directory_descriptor = os.open(marker_path.parent, os.O_RDONLY)
        os.fsync(directory_descriptor)
    except OSError:
        pass
    finally:
        if directory_descriptor is not None:
            os.close(directory_descriptor)


__all__ = [
    "ACCOUNT_HMAC_DOMAIN",
    "InvalidAccountIdentity",
    "canonicalize_google_email",
    "derive_managed_account_id",
    "ensure_identity_key_marker",
]
