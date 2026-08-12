"""Operator-visible account credentials stored next to each managed account.

The enrollment plane deliberately keeps credentials transient.  The console,
however, has to answer "which account is this and what is its password", so
this store persists the operator's own inventory in plaintext under the same
persistent volume as the profiles.  Records live at
``data/accounts/<account_id>/credentials.json`` with 0600 permissions and are
never written to logs, Git, or any response outside the authenticated console
API.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CREDENTIALS_FILENAME = "credentials.json"
CREDENTIALS_SCHEMA = 1

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_FIELD_LENGTH = 512


class InvalidCredentialRecord(ValueError):
    """A credential record is malformed and must not be persisted."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_account_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or _ACCOUNT_ID_RE.fullmatch(value) is None
        or ".." in value
        or value.endswith(".")
    ):
        raise InvalidCredentialRecord("account_id is not a safe identifier")
    return value


def _clean_optional(value: object, *, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidCredentialRecord(f"{name} must be a string or null")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_FIELD_LENGTH or "\n" in cleaned or "\r" in cleaned:
        raise InvalidCredentialRecord(f"{name} is invalid")
    return cleaned


def _clean_required(value: object, *, name: str) -> str:
    cleaned = _clean_optional(value, name=name)
    if cleaned is None:
        raise InvalidCredentialRecord(f"{name} is required")
    return cleaned


@dataclass(frozen=True, slots=True)
class AccountCredentials:
    """One operator-owned credential record for a managed account."""

    account_id: str
    email: str
    password: str
    recovery_email: str | None = None
    totp_secret: str | None = None
    proxy_url: str | None = None
    note: str | None = None
    enabled: bool = True
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "account_id", _validate_account_id(self.account_id))
        object.__setattr__(self, "email", _clean_required(self.email, name="email"))
        object.__setattr__(
            self, "password", _clean_required(self.password, name="password")
        )
        object.__setattr__(
            self,
            "recovery_email",
            _clean_optional(self.recovery_email, name="recovery_email"),
        )
        object.__setattr__(
            self,
            "totp_secret",
            _clean_optional(self.totp_secret, name="totp_secret"),
        )
        object.__setattr__(
            self, "proxy_url", _clean_optional(self.proxy_url, name="proxy_url")
        )
        object.__setattr__(self, "note", _clean_optional(self.note, name="note"))
        object.__setattr__(self, "enabled", bool(self.enabled))
        now = _utc_now()
        if not self.created_at:
            object.__setattr__(self, "created_at", now)
        if not self.updated_at:
            object.__setattr__(self, "updated_at", now)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["schema"] = CREDENTIALS_SCHEMA
        return data

    @classmethod
    def from_dict(cls, data: object) -> "AccountCredentials":
        if not isinstance(data, dict):
            raise InvalidCredentialRecord("credential record is not an object")
        try:
            return cls(
                account_id=data["account_id"],
                email=data["email"],
                password=data["password"],
                recovery_email=data.get("recovery_email"),
                totp_secret=data.get("totp_secret"),
                proxy_url=data.get("proxy_url"),
                note=data.get("note"),
                enabled=bool(data.get("enabled", True)),
                created_at=str(data.get("created_at") or ""),
                updated_at=str(data.get("updated_at") or ""),
            )
        except KeyError:
            raise InvalidCredentialRecord("credential record is incomplete") from None


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Write 0600 JSON atomically so a reader never sees a partial record."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_temp = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(raw_temp)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise
    directory_descriptor: int | None = None
    try:
        directory_descriptor = os.open(path.parent, os.O_RDONLY)
        os.fsync(directory_descriptor)
    except OSError:
        pass
    finally:
        if directory_descriptor is not None:
            os.close(directory_descriptor)


class CredentialStore:
    """Read and write per-account credential records under one accounts root."""

    def __init__(self, accounts_dir: Path) -> None:
        self._accounts_dir = Path(accounts_dir)

    @property
    def accounts_dir(self) -> Path:
        return self._accounts_dir

    def path_for(self, account_id: str) -> Path:
        return (
            self._accounts_dir
            / _validate_account_id(account_id)
            / CREDENTIALS_FILENAME
        )

    def get(self, account_id: str) -> AccountCredentials | None:
        """Return one record, or None when absent or unreadable."""

        path = self.path_for(account_id)
        if not path.is_file():
            return None
        try:
            record = AccountCredentials.from_dict(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except (InvalidCredentialRecord, OSError, ValueError):
            return None
        if record.account_id != account_id:
            return None
        return record

    def list_all(self) -> dict[str, AccountCredentials]:
        """Return every readable record keyed by account ID."""

        records: dict[str, AccountCredentials] = {}
        if not self._accounts_dir.is_dir():
            return records
        try:
            children = sorted(self._accounts_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return records
        for child in children:
            if not child.is_dir():
                continue
            try:
                record = self.get(child.name)
            except InvalidCredentialRecord:
                continue
            if record is not None:
                records[record.account_id] = record
        return records

    def put(self, record: AccountCredentials) -> AccountCredentials:
        """Persist a record, preserving ``created_at`` of an existing one."""

        if not isinstance(record, AccountCredentials):
            raise InvalidCredentialRecord("AccountCredentials is required")
        existing = self.get(record.account_id)
        created_at = existing.created_at if existing is not None else record.created_at
        stored = replace(record, created_at=created_at, updated_at=_utc_now())
        _atomic_write_private_json(self.path_for(stored.account_id), stored.to_dict())
        return stored

    def update(self, account_id: str, **changes: Any) -> AccountCredentials | None:
        """Apply a partial update to an existing record."""

        existing = self.get(account_id)
        if existing is None:
            return None
        allowed = {
            "email",
            "password",
            "recovery_email",
            "totp_secret",
            "proxy_url",
            "note",
            "enabled",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise InvalidCredentialRecord("unsupported credential field")
        return self.put(replace(existing, **changes))

    def delete(self, account_id: str) -> bool:
        """Remove one record; returns whether a file was deleted."""

        path = self.path_for(account_id)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError:
            raise InvalidCredentialRecord("credential record could not be removed")
        return True


__all__ = [
    "CREDENTIALS_FILENAME",
    "CREDENTIALS_SCHEMA",
    "AccountCredentials",
    "CredentialStore",
    "InvalidCredentialRecord",
]
