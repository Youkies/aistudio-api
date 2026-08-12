"""Encrypted, process-safe storage for proxy endpoints.

The vault deliberately owns no configuration discovery.  A 32-byte master key
must be supplied by the caller either when the vault is constructed or for an
individual operation.  Proxy URLs are authenticated and encrypted before they
reach disk; only opaque references and operational timestamps remain visible.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import fcntl
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


VAULT_SCHEMA = "aistudio.proxy-vault"
VAULT_VERSION = 1

_OPAQUE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
_DOCUMENT_FIELDS = frozenset({"schema", "version", "records"})
_RECORD_FIELDS = frozenset(
    {"proxy_ref", "nonce", "ciphertext", "created_at", "updated_at"}
)
_AES_256_KEY_BYTES = 32
_GCM_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_MAX_PROXY_URL_BYTES = 16 * 1024
_MAX_VAULT_BYTES = 16 * 1024 * 1024


class ProxyVaultError(RuntimeError):
    """Base class for sanitized proxy-vault failures."""


class InvalidMasterKeyError(ProxyVaultError, ValueError):
    """The caller did not supply exactly 32 key bytes."""


class InvalidProxyReferenceError(ProxyVaultError, ValueError):
    """A proxy reference was not an opaque, bounded identifier."""


class InvalidProxyURLError(ProxyVaultError, ValueError):
    """A proxy endpoint failed strict validation."""


class ProxyReferenceNotFoundError(ProxyVaultError, LookupError):
    """No encrypted endpoint exists for the requested opaque reference."""


class ProxyVaultIntegrityError(ProxyVaultError):
    """The vault schema, ciphertext, or authentication tag is invalid."""


class ProxyVaultIOError(ProxyVaultError):
    """A filesystem or locking operation failed."""


def _validate_master_key(master_key: object) -> bytes:
    if not isinstance(master_key, bytes) or len(master_key) != _AES_256_KEY_BYTES:
        raise InvalidMasterKeyError("master key must be exactly 32 bytes")
    return master_key


def _validate_proxy_ref(proxy_ref: object) -> str:
    if not isinstance(proxy_ref, str) or not _OPAQUE_REF_PATTERN.fullmatch(
        proxy_ref
    ):
        raise InvalidProxyReferenceError(
            "proxy reference must be an opaque identifier"
        )
    return proxy_ref


def _validate_proxy_url(proxy_url: object) -> str:
    """Validate an endpoint without ever interpolating it into an error."""

    if not isinstance(proxy_url, str):
        raise InvalidProxyURLError("proxy URL is invalid")
    try:
        encoded = proxy_url.encode("utf-8")
    except UnicodeError:
        raise InvalidProxyURLError("proxy URL is invalid") from None
    if not encoded or len(encoded) > _MAX_PROXY_URL_BYTES:
        raise InvalidProxyURLError("proxy URL is invalid")
    if any(character.isspace() or ord(character) < 0x20 for character in proxy_url):
        raise InvalidProxyURLError("proxy URL is invalid")

    try:
        parsed = urlsplit(proxy_url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        # Accessing ``port`` makes urllib validate brackets and numeric ranges.
        parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise InvalidProxyURLError("proxy URL is invalid") from None

    if (
        scheme not in _ALLOWED_PROXY_SCHEMES
        or not parsed.netloc
        or not hostname
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise InvalidProxyURLError("proxy URL is invalid")
    return proxy_url


def _validate_timestamp(value: object) -> str:
    if not isinstance(value, str):
        raise ProxyVaultIntegrityError("proxy vault record is invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ProxyVaultIntegrityError("proxy vault record is invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProxyVaultIntegrityError("proxy vault record is invalid")
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _aad(proxy_ref: str) -> bytes:
    """Bind ciphertext to both the schema version and opaque reference."""

    return f"{VAULT_SCHEMA}\x00{VAULT_VERSION}\x00{proxy_ref}".encode("utf-8")


def _encode_bytes(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _decode_bytes(value: object) -> bytes:
    if not isinstance(value, str):
        raise ProxyVaultIntegrityError("proxy vault record is invalid")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ProxyVaultIntegrityError("proxy vault record is invalid") from None


class ProxyVault:
    """Store encrypted proxy URLs behind non-secret opaque references.

    The optional per-operation ``master_key`` is useful when a dependency
    injector wants the vault object itself to remain unkeyed.  It never reads an
    environment variable or configuration file, and its representation hides
    both filesystem and key material.
    """

    __slots__ = ("_path", "_lock_path", "_master_key")

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        master_key: bytes | None = None,
    ) -> None:
        self._path = Path(path)
        self._lock_path = self._path.with_name(f".{self._path.name}.lock")
        self._master_key = (
            None if master_key is None else _validate_master_key(master_key)
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def put(
        self,
        proxy_ref: str,
        proxy_url: str,
        *,
        master_key: bytes | None = None,
    ) -> None:
        """Create or replace one encrypted endpoint atomically."""

        validated_ref = _validate_proxy_ref(proxy_ref)
        validated_url = _validate_proxy_url(proxy_url)
        key = self._select_key(master_key)

        with self._exclusive_lock():
            records, _ = self._load_and_authenticate(key)
            now = _utc_now()
            prior = records.get(validated_ref)
            created_at = prior["created_at"] if prior is not None else now
            nonce = os.urandom(_GCM_NONCE_BYTES)
            ciphertext = AESGCM(key).encrypt(
                nonce,
                validated_url.encode("utf-8"),
                _aad(validated_ref),
            )
            records[validated_ref] = {
                "proxy_ref": validated_ref,
                "nonce": _encode_bytes(nonce),
                "ciphertext": _encode_bytes(ciphertext),
                "created_at": created_at,
                "updated_at": now,
            }
            self._write_document(records)

    def resolve(
        self,
        proxy_ref: str,
        *,
        master_key: bytes | None = None,
    ) -> str:
        """Decrypt an endpoint for transient runtime use."""

        validated_ref = _validate_proxy_ref(proxy_ref)
        key = self._select_key(master_key)
        with self._exclusive_lock():
            records, plaintext = self._load_and_authenticate(key)
            if validated_ref not in records:
                raise ProxyReferenceNotFoundError("proxy reference was not found")
            return plaintext[validated_ref]

    def delete(
        self,
        proxy_ref: str,
        *,
        master_key: bytes | None = None,
    ) -> bool:
        """Delete an endpoint, returning whether it existed."""

        validated_ref = _validate_proxy_ref(proxy_ref)
        key = self._select_key(master_key)
        with self._exclusive_lock():
            records, _ = self._load_and_authenticate(key)
            if validated_ref not in records:
                return False
            del records[validated_ref]
            self._write_document(records)
            return True

    def list_refs(self, *, master_key: bytes | None = None) -> tuple[str, ...]:
        """Return authenticated opaque references in stable order."""

        key = self._select_key(master_key)
        with self._exclusive_lock():
            records, _ = self._load_and_authenticate(key)
            return tuple(sorted(records))

    def _select_key(self, per_call_key: bytes | None) -> bytes:
        selected = self._master_key if per_call_key is None else per_call_key
        return _validate_master_key(selected)

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        """Serialize complete read-modify-write cycles across processes."""

        lock_fd: int | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            lock_fd = os.open(self._lock_path, flags, 0o600)
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise OSError
            os.fchmod(lock_fd, 0o600)
        except OSError:
            if lock_fd is not None:
                os.close(lock_fd)
            raise ProxyVaultIOError("proxy vault lock could not be opened") from None

        assert lock_fd is not None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        except ProxyVaultError:
            raise
        except OSError:
            raise ProxyVaultIOError("proxy vault operation failed") from None
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)

    def _load_and_authenticate(
        self,
        key: bytes,
    ) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
        if not self._path.exists():
            return {}, {}
        document = self._read_document()
        records = self._parse_document(document)
        plaintext: dict[str, str] = {}
        cipher = AESGCM(key)

        # Authenticate every record so a wrong key or partially damaged vault
        # fails closed even when the requested reference itself looks intact.
        for proxy_ref, record in records.items():
            nonce = _decode_bytes(record["nonce"])
            ciphertext = _decode_bytes(record["ciphertext"])
            if len(nonce) != _GCM_NONCE_BYTES or len(ciphertext) <= _GCM_TAG_BYTES:
                raise ProxyVaultIntegrityError("proxy vault record is invalid")
            try:
                decrypted = cipher.decrypt(
                    nonce,
                    ciphertext,
                    _aad(proxy_ref),
                )
                proxy_url = decrypted.decode("utf-8")
            except (InvalidTag, UnicodeError, ValueError):
                raise ProxyVaultIntegrityError(
                    "proxy vault authentication failed"
                ) from None
            plaintext[proxy_ref] = _validate_decrypted_url(proxy_url)
        return records, plaintext

    def _read_document(self) -> Any:
        flags = os.O_RDONLY
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            file_fd = os.open(self._path, flags)
            try:
                file_stat = os.fstat(file_fd)
                if not stat.S_ISREG(file_stat.st_mode):
                    raise ProxyVaultIntegrityError("proxy vault file is invalid")
                if file_stat.st_size > _MAX_VAULT_BYTES:
                    raise ProxyVaultIntegrityError("proxy vault file is invalid")
                os.fchmod(file_fd, 0o600)
                with os.fdopen(file_fd, "rb", closefd=False) as handle:
                    payload = handle.read(_MAX_VAULT_BYTES + 1)
            finally:
                os.close(file_fd)
        except ProxyVaultError:
            raise
        except OSError:
            raise ProxyVaultIOError("proxy vault file could not be read") from None
        if len(payload) > _MAX_VAULT_BYTES:
            raise ProxyVaultIntegrityError("proxy vault file is invalid")
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise ProxyVaultIntegrityError("proxy vault document is invalid") from None

    @staticmethod
    def _parse_document(document: object) -> dict[str, dict[str, str]]:
        if not isinstance(document, dict) or set(document) != _DOCUMENT_FIELDS:
            raise ProxyVaultIntegrityError("proxy vault document is invalid")
        if (
            document.get("schema") != VAULT_SCHEMA
            or type(document.get("version")) is not int
            or document.get("version") != VAULT_VERSION
            or not isinstance(document.get("records"), list)
        ):
            raise ProxyVaultIntegrityError("proxy vault schema is unsupported")

        parsed_records: dict[str, dict[str, str]] = {}
        for raw_record in document["records"]:
            if not isinstance(raw_record, dict) or set(raw_record) != _RECORD_FIELDS:
                raise ProxyVaultIntegrityError("proxy vault record is invalid")
            try:
                proxy_ref = _validate_proxy_ref(raw_record["proxy_ref"])
            except InvalidProxyReferenceError:
                raise ProxyVaultIntegrityError(
                    "proxy vault record is invalid"
                ) from None
            if proxy_ref in parsed_records:
                raise ProxyVaultIntegrityError("proxy vault record is invalid")
            created_at = _validate_timestamp(raw_record["created_at"])
            updated_at = _validate_timestamp(raw_record["updated_at"])
            if datetime.fromisoformat(updated_at) < datetime.fromisoformat(created_at):
                raise ProxyVaultIntegrityError("proxy vault record is invalid")
            # Decode once here to reject malformed encodings before cryptography.
            _decode_bytes(raw_record["nonce"])
            _decode_bytes(raw_record["ciphertext"])
            parsed_records[proxy_ref] = {
                "proxy_ref": proxy_ref,
                "nonce": raw_record["nonce"],
                "ciphertext": raw_record["ciphertext"],
                "created_at": created_at,
                "updated_at": updated_at,
            }
        return parsed_records

    def _write_document(self, records: dict[str, dict[str, str]]) -> None:
        document = {
            "schema": VAULT_SCHEMA,
            "version": VAULT_VERSION,
            "records": [records[proxy_ref] for proxy_ref in sorted(records)],
        }
        payload = (
            json.dumps(document, ensure_ascii=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if len(payload) > _MAX_VAULT_BYTES:
            raise ProxyVaultIntegrityError("proxy vault document is too large")

        temp_fd: int | None = None
        temp_path: Path | None = None
        try:
            temp_fd, temp_name = tempfile.mkstemp(
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                suffix=".tmp",
            )
            temp_path = Path(temp_name)
            os.fchmod(temp_fd, 0o600)
            with os.fdopen(temp_fd, "wb") as handle:
                temp_fd = None
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._path)
            temp_path = None

            directory_fd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            raise ProxyVaultIOError("proxy vault file could not be written") from None
        finally:
            if temp_fd is not None:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass


def _validate_decrypted_url(proxy_url: str) -> str:
    """Convert validation failures from decrypted data into integrity errors."""

    try:
        return _validate_proxy_url(proxy_url)
    except InvalidProxyURLError:
        raise ProxyVaultIntegrityError("proxy vault plaintext is invalid") from None


__all__ = [
    "InvalidMasterKeyError",
    "InvalidProxyReferenceError",
    "InvalidProxyURLError",
    "ProxyReferenceNotFoundError",
    "ProxyVault",
    "ProxyVaultError",
    "ProxyVaultIOError",
    "ProxyVaultIntegrityError",
    "VAULT_SCHEMA",
    "VAULT_VERSION",
]
