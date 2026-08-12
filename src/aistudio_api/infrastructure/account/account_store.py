"""账号存储层，管理多 Google 账号的注册表和 storage state。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from aistudio_api.infrastructure.account.profile_bundle import (
    PROFILE_BUNDLE_BLOCKED_BUILD_READINESS_VALUES,
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_VALUES,
)

# 默认搜索路径（与 config.py 保持一致）
_SEARCH_ROOTS: list[Path] = [
    Path.cwd(),
    Path(__file__).resolve().parents[4],  # src/aistudio_api/infrastructure/account -> 项目根
]

_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROFILE_BUNDLE_IMPORT_PRODUCER = "profile-bundle-import"
_WINDOWS_RESERVED_BASENAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


class InvalidIdentifierError(ValueError):
    """An external identifier is unsafe for cross-platform path use."""


def _validate_identifier(value: object, *, kind: str) -> str:
    """Return a bounded ASCII identifier without echoing rejected input."""

    if (
        not isinstance(value, str)
        or not _IDENTIFIER_PATTERN.fullmatch(value)
        or value.endswith(".")
        or ".." in value
        or value.split(".", 1)[0].upper() in _WINDOWS_RESERVED_BASENAMES
    ):
        raise InvalidIdentifierError(
            f"{kind} must be a cross-platform-safe opaque identifier"
        )
    return value


def _validate_account_id(account_id: object) -> str:
    value = _validate_identifier(account_id, kind="account_id")
    if value.casefold() == "registry.json":
        raise InvalidIdentifierError(
            "account_id conflicts with account-store metadata"
        )
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write a file durably without exposing a partially-written destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)

        # Persist the directory entry where supported. Some filesystems reject
        # fsync on directories, so the already-atomic replacement remains valid.
        directory_fd: int | None = None
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            os.fsync(directory_fd)
        except OSError:
            pass
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
    except BaseException:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    payload = (
        json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(path, payload)


def _generate_generation_id() -> str:
    """Generate an opaque filesystem-safe generation ID."""
    import secrets

    return f"gen_{secrets.token_hex(8)}"


def _validate_generation_id(generation_id: object) -> str:
    return _validate_identifier(generation_id, kind="generation_id")


def _validate_source_readiness(value: object) -> str | None:
    """Validate authenticated bundle readiness without accepting lookalikes."""

    if value is None:
        return None
    if (
        type(value) is not str
        or value not in PROFILE_BUNDLE_BUILD_READINESS_VALUES
    ):
        raise ValueError("generation source readiness is invalid")
    return value


def _resolve_accounts_dir() -> Path:
    """发现 accounts 目录，默认为 data/accounts。"""
    env = os.getenv("AISTUDIO_ACCOUNTS_DIR")
    if env:
        return Path(env).resolve()
    for root in _SEARCH_ROOTS:
        candidate = root / "data" / "accounts"
        if candidate.is_dir():
            return candidate
    # 默认在第一个搜索根下创建
    return (_SEARCH_ROOTS[0] / "data" / "accounts").resolve()


def _resolve_legacy_auth_file() -> Path | None:
    """查找遗留的 data/auth.json 文件。"""
    for root in _SEARCH_ROOTS:
        candidate = root / "data" / "auth.json"
        if candidate.is_file():
            return candidate
    return None


def _generate_account_id() -> str:
    """生成 acc_ 前缀的随机 ID。"""
    import secrets
    return f"acc_{secrets.token_hex(4)}"


@dataclass
class AccountMeta:
    """账号元数据。"""
    id: str
    name: str
    email: str | None
    created_at: str
    last_used: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountMeta:
        return cls(**data)


@dataclass
class Registry:
    """账号注册表。"""
    accounts: dict[str, AccountMeta]
    active_account_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accounts": {k: v.to_dict() for k, v in self.accounts.items()},
            "active_account_id": self.active_account_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Registry:
        accounts = {
            k: AccountMeta.from_dict(v) for k, v in data.get("accounts", {}).items()
        }
        return cls(
            accounts=accounts,
            active_account_id=data.get("active_account_id"),
        )


def _validate_registry_identifiers(registry: Registry) -> None:
    """Reject unsafe, mismatched, or case-colliding persisted account IDs."""

    normalized: set[str] = set()
    for registry_id, meta in registry.accounts.items():
        safe_registry_id = _validate_account_id(registry_id)
        safe_meta_id = _validate_account_id(meta.id)
        if safe_registry_id != safe_meta_id:
            raise InvalidIdentifierError(
                "account registry identifiers do not match"
            )
        collision_key = safe_registry_id.casefold()
        if collision_key in normalized:
            raise InvalidIdentifierError(
                "account identifiers conflict across filesystems"
            )
        normalized.add(collision_key)

    active_id = registry.active_account_id
    if active_id is not None:
        safe_active_id = _validate_account_id(active_id)
        if safe_active_id not in registry.accounts:
            raise InvalidIdentifierError(
                "active account identifier is not registered"
            )


@dataclass(frozen=True)
class GenerationMeta:
    """Immutable metadata for one account profile generation."""

    generation_id: str
    account_id: str
    created_at: str
    fingerprint_key: str | None = None
    proxy_ref: str | None = None
    producer: str | None = None
    source_readiness: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GenerationMeta:
        source_readiness = _validate_source_readiness(
            data.get("source_readiness")
        )
        producer = data.get("producer")
        if (
            producer == _PROFILE_BUNDLE_IMPORT_PRODUCER
            and source_readiness is None
        ):
            raise ValueError(
                "imported generation source readiness is required"
            )
        return cls(
            generation_id=data["generation_id"],
            account_id=data["account_id"],
            created_at=data["created_at"],
            fingerprint_key=data.get("fingerprint_key"),
            proxy_ref=data.get("proxy_ref"),
            producer=producer,
            source_readiness=source_readiness,
        )


@dataclass(frozen=True)
class GenerationState:
    """Atomic generation pointers and the active runtime identity.

    ``fingerprint_key`` and ``proxy_ref`` describe only the active generation.
    Candidate identity remains in that generation's immutable manifest.
    """

    candidate_generation_id: str | None = None
    active_generation_id: str | None = None
    previous_generation_id: str | None = None
    activation_revision: int = 0
    fingerprint_key: str | None = None
    proxy_ref: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GenerationState:
        return cls(
            candidate_generation_id=data.get("candidate_generation_id"),
            active_generation_id=data.get("active_generation_id"),
            previous_generation_id=data.get("previous_generation_id"),
            activation_revision=int(
                data.get("activation_revision", data.get("revision", 0))
            ),
            fingerprint_key=data.get("fingerprint_key"),
            proxy_ref=data.get("proxy_ref"),
            updated_at=data.get("updated_at"),
        )


def _validate_generation_state_identifiers(state: GenerationState) -> None:
    for generation_id in (
        state.candidate_generation_id,
        state.active_generation_id,
        state.previous_generation_id,
    ):
        if generation_id is not None:
            _validate_generation_id(generation_id)


class GenerationConflictError(RuntimeError):
    """Raised when a generation pointer CAS observes a stale revision."""


class GenerationNotFoundError(LookupError):
    """Raised when a requested account generation does not exist."""


class GenerationNotReadyError(RuntimeError):
    """Raised when immutable source readiness forbids serving activation."""


class GenerationCleanupError(RuntimeError):
    """Generation retention could not finish and may be retried safely."""


class AccountStore:
    """账号存储管理器。"""

    _GENERATION_STATE_FILE = "active-generation.json"
    _GENERATION_MANIFEST_FILE = "manifest.json"
    _GENERATION_LOCK_FILE = ".generation.lock"

    def __init__(self, accounts_dir: Path | None = None) -> None:
        self._accounts_dir = accounts_dir or _resolve_accounts_dir()
        self._registry_path = self._accounts_dir / "registry.json"
        self._registry: Registry | None = None
        self._ensure_dirs()
        self._migrate_legacy_if_needed()

    def _ensure_dirs(self) -> None:
        """确保目录存在。"""
        self._accounts_dir.mkdir(parents=True, exist_ok=True)

    @property
    def accounts_dir(self) -> Path:
        """Return the managed root for startup integrity checks."""

        return self._accounts_dir

    def _migrate_legacy_if_needed(self) -> None:
        """如果 accounts 目录为空且存在 data/auth.json，自动迁移。"""
        if self._registry_path.exists():
            return  # 已有注册表，无需迁移
        legacy = _resolve_legacy_auth_file()
        if legacy is None:
            return
        # 创建一个迁移账号
        account_id = "acc_migrated"
        now = datetime.now(timezone.utc).isoformat()
        meta = AccountMeta(
            id=account_id,
            name="迁移的账号",
            email=None,
            created_at=now,
            last_used=now,
        )
        account_dir = self._accounts_dir / account_id
        account_dir.mkdir(parents=True, exist_ok=True)
        # 复制 auth.json
        _atomic_write_bytes(account_dir / "auth.json", legacy.read_bytes())
        # 写入 meta.json
        _atomic_write_json(account_dir / "meta.json", meta.to_dict())
        # 创建注册表
        registry = Registry(
            accounts={account_id: meta},
            active_account_id=account_id,
        )
        self._save_registry(registry)

    def _load_registry(self) -> Registry:
        """加载注册表。"""
        if self._registry is not None:
            _validate_registry_identifiers(self._registry)
            return self._registry
        if not self._registry_path.exists():
            self._registry = Registry(accounts={})
            return self._registry
        try:
            data = json.loads(self._registry_path.read_text(encoding="utf-8"))
            registry = Registry.from_dict(data)
        except (
            AttributeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            raise ValueError("account registry is invalid") from None
        _validate_registry_identifiers(registry)
        self._registry = registry
        return self._registry

    def _save_registry(self, registry: Registry) -> None:
        """保存注册表。"""
        _validate_registry_identifiers(registry)
        _atomic_write_json(self._registry_path, registry.to_dict())
        self._registry = registry

    def _account_dir(self, account_id: str) -> Path:
        return self._accounts_dir / _validate_account_id(account_id)

    def _generation_state_path(self, account_id: str) -> Path:
        return self._account_dir(account_id) / self._GENERATION_STATE_FILE

    def _generations_dir(self, account_id: str) -> Path:
        return self._account_dir(account_id) / "generations"

    def _generation_dir(self, account_id: str, generation_id: str) -> Path:
        return self._generations_dir(account_id) / _validate_generation_id(
            generation_id
        )

    def _generation_manifest_path(
        self,
        account_id: str,
        generation_id: str,
    ) -> Path:
        return (
            self._generation_dir(account_id, generation_id)
            / self._GENERATION_MANIFEST_FILE
        )

    def _load_generation_state_from_disk(self, account_id: str) -> GenerationState:
        _validate_account_id(account_id)
        path = self._generation_state_path(account_id)
        if not path.exists():
            return GenerationState()
        try:
            state = GenerationState.from_dict(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except (
            AttributeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            raise ValueError("generation state is invalid") from None
        _validate_generation_state_identifiers(state)

        # Older writers copied candidate identity into the state before the
        # active pointer changed. Reconcile it from the active manifest on read
        # so consumers never mistake a staged proxy/fingerprint for production.
        if state.active_generation_id is not None:
            active_meta = self._load_generation_meta_from_disk(
                account_id,
                state.active_generation_id,
            )
            return replace(
                state,
                fingerprint_key=(
                    active_meta.fingerprint_key if active_meta is not None else None
                ),
                proxy_ref=active_meta.proxy_ref if active_meta is not None else None,
            )

        if state.candidate_generation_id is not None:
            # With no active generation there is no active generation identity.
            # A pointer-free legacy state may still retain legacy identity below.
            return replace(state, fingerprint_key=None, proxy_ref=None)
        return state

    def _load_generation_meta_from_disk(
        self,
        account_id: str,
        generation_id: str,
    ) -> GenerationMeta | None:
        """Read one manifest without re-entering account/state lookups."""

        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        manifest_path = self._generation_manifest_path(
            safe_account_id,
            safe_generation_id,
        )
        if not manifest_path.is_file():
            return None
        try:
            meta = GenerationMeta.from_dict(
                json.loads(manifest_path.read_text(encoding="utf-8"))
            )
            manifest_generation_id = _validate_generation_id(meta.generation_id)
            manifest_account_id = _validate_account_id(meta.account_id)
        except (
            AttributeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            raise ValueError("generation manifest is invalid") from None
        if (
            manifest_generation_id != safe_generation_id
            or manifest_account_id != safe_account_id
        ):
            raise InvalidIdentifierError(
                "generation manifest identifiers do not match its path"
            )
        return meta

    def _save_generation_state(
        self,
        account_id: str,
        state: GenerationState,
    ) -> None:
        _validate_account_id(account_id)
        _validate_generation_state_identifiers(state)
        _atomic_write_json(self._generation_state_path(account_id), state.to_dict())

    @contextmanager
    def _generation_lock(self, account_id: str) -> Iterator[None]:
        """Serialize generation pointer updates across store instances/processes."""
        import fcntl

        account_dir = self._account_dir(_validate_account_id(account_id))
        account_dir.mkdir(parents=True, exist_ok=True)
        lock_path = account_dir / self._GENERATION_LOCK_FILE
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _ensure_account_identifier_available(
        self,
        registry: Registry,
        account_id: str,
    ) -> None:
        """Reject identifiers that alias an existing name on Windows/macOS."""

        safe_account_id = _validate_account_id(account_id)
        normalized = safe_account_id.casefold()
        for existing_id in registry.accounts:
            if existing_id.casefold() == normalized and existing_id != safe_account_id:
                raise InvalidIdentifierError(
                    "account identifier conflicts across filesystems"
                )

        registered_exactly = safe_account_id in registry.accounts
        for child in self._accounts_dir.iterdir():
            if child.name.casefold() != normalized:
                continue
            if registered_exactly and child.name == safe_account_id:
                continue
            raise InvalidIdentifierError(
                "account identifier conflicts with existing storage"
            )

    def _ensure_generation_identifier_available(
        self,
        account_id: str,
        generation_id: str,
    ) -> None:
        """Reject exact and case-folded generation directory collisions."""

        safe_generation_id = _validate_generation_id(generation_id)
        generations_dir = self._generations_dir(account_id)
        if not generations_dir.exists():
            return
        normalized = safe_generation_id.casefold()
        for child in generations_dir.iterdir():
            if child.name.casefold() == normalized:
                raise InvalidIdentifierError(
                    "generation identifier conflicts with existing storage"
                )

    @staticmethod
    def _state_references_generation(
        state: GenerationState,
        generation_id: str,
    ) -> bool:
        return generation_id in {
            state.candidate_generation_id,
            state.active_generation_id,
            state.previous_generation_id,
        }

    def _validated_generation_removal_path(
        self,
        account_id: str,
        generation_id: str,
        *,
        require_manifest: bool,
    ) -> Path:
        """Resolve one deletion target without trusting directory contents."""

        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        generations_dir, resolved_generations_dir = (
            self._validated_generations_root(safe_account_id)
        )
        generation_dir = self._generation_dir(
            safe_account_id,
            safe_generation_id,
        )
        try:
            if (
                generation_dir.parent != generations_dir
                or generation_dir.name != safe_generation_id
                or generation_dir.is_symlink()
                or not generation_dir.is_dir()
            ):
                raise ValueError
            resolved_generation_dir = generation_dir.resolve(strict=True)
            if (
                resolved_generation_dir.parent != resolved_generations_dir
                or resolved_generation_dir == resolved_generations_dir
            ):
                raise ValueError
            if require_manifest:
                manifest_path = generation_dir / self._GENERATION_MANIFEST_FILE
                if manifest_path.is_symlink() or not manifest_path.is_file():
                    raise ValueError
                meta = self._load_generation_meta_from_disk(
                    safe_account_id,
                    safe_generation_id,
                )
                if meta is None:
                    raise ValueError
        except (InvalidIdentifierError, OSError, RuntimeError, ValueError):
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None
        return generation_dir

    def _validated_generations_root(
        self,
        account_id: str,
    ) -> tuple[Path, Path]:
        """Validate the account-local generations root before any traversal."""

        safe_account_id = _validate_account_id(account_id)
        account_dir = self._account_dir(safe_account_id)
        generations_dir = self._generations_dir(safe_account_id)
        try:
            accounts_root = self._accounts_dir.resolve(strict=True)
            if account_dir.is_symlink() or not account_dir.is_dir():
                raise ValueError
            resolved_account_dir = account_dir.resolve(strict=True)
            if resolved_account_dir.parent != accounts_root:
                raise ValueError
            if generations_dir.is_symlink() or not generations_dir.is_dir():
                raise ValueError
            resolved_generations_dir = generations_dir.resolve(strict=True)
            if (
                resolved_generations_dir.parent != resolved_account_dir
                or resolved_generations_dir.name != "generations"
            ):
                raise ValueError
        except (InvalidIdentifierError, OSError, RuntimeError, ValueError):
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None
        return generations_dir, resolved_generations_dir

    def _remove_generation_locked(
        self,
        account_id: str,
        generation_id: str,
        *,
        require_manifest: bool,
    ) -> None:
        target = self._validated_generation_removal_path(
            account_id,
            generation_id,
            require_manifest=require_manifest,
        )
        try:
            # Modern Python uses fd-relative traversal where the platform
            # supports it. The root itself has just been rejected if symlinked.
            shutil.rmtree(target)
        except Exception:
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None

    def _prune_generations_locked(
        self,
        account_id: str,
        state: GenerationState,
        protected_generation_ids: frozenset[str],
    ) -> tuple[str, ...]:
        """Delete only complete generations unreferenced by locked state."""

        safe_account_id = _validate_account_id(account_id)
        _validate_generation_state_identifiers(state)
        generations_dir = self._generations_dir(safe_account_id)
        try:
            generations_dir.lstat()
        except FileNotFoundError:
            return ()
        except OSError:
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None
        generations_dir, _ = self._validated_generations_root(safe_account_id)

        try:
            children = sorted(generations_dir.iterdir(), key=lambda path: path.name)
        except OSError:
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None

        protected = set(protected_generation_ids)
        protected.update(
            generation_id
            for generation_id in (
                state.active_generation_id,
                state.previous_generation_id,
                state.candidate_generation_id,
            )
            if generation_id is not None
        )
        normalized_names: set[str] = set()
        removal_targets: list[tuple[str, Path]] = []
        try:
            for child in children:
                generation_id = _validate_generation_id(child.name)
                normalized = generation_id.casefold()
                if normalized in normalized_names:
                    raise ValueError
                normalized_names.add(normalized)
                if generation_id in protected:
                    continue
                target = self._validated_generation_removal_path(
                    safe_account_id,
                    generation_id,
                    require_manifest=True,
                )
                if target != child:
                    raise ValueError
                removal_targets.append((generation_id, target))
        except (GenerationCleanupError, InvalidIdentifierError, ValueError):
            raise GenerationCleanupError(
                "generation cleanup could not be completed safely"
            ) from None

        removed: list[str] = []
        for generation_id, expected_target in removal_targets:
            # Re-resolve immediately before each destructive call. This also
            # detects a path exchanged after the validation pass.
            target = self._validated_generation_removal_path(
                safe_account_id,
                generation_id,
                require_manifest=True,
            )
            if target != expected_target:
                raise GenerationCleanupError(
                    "generation cleanup could not be completed safely"
                )
            self._remove_generation_locked(
                safe_account_id,
                generation_id,
                require_manifest=True,
            )
            removed.append(generation_id)
        return tuple(removed)

    def list_accounts(self) -> list[AccountMeta]:
        """列出所有账号。"""
        registry = self._load_registry()
        return list(registry.accounts.values())

    def get_account(self, account_id: str) -> AccountMeta | None:
        """获取单个账号。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        return registry.accounts.get(safe_account_id)

    def get_active_account(self) -> AccountMeta | None:
        """获取当前活跃账号。"""
        registry = self._load_registry()
        if registry.active_account_id is None:
            return None
        return registry.accounts.get(registry.active_account_id)

    def get_active_auth_path(self) -> Path | None:
        """获取当前活跃账号的 auth.json 路径。"""
        account = self.get_active_account()
        if account is None:
            return None
        state = self._load_generation_state_from_disk(account.id)
        if state.active_generation_id is not None:
            return self.get_generation_auth_path(
                account.id,
                state.active_generation_id,
                require_exists=True,
            )
        return self._account_dir(account.id) / "auth.json"

    def get_active_profile_path(self) -> Path | None:
        """Return the active generation profile, or the legacy profile path."""
        account = self.get_active_account()
        if account is None:
            return None
        state = self._load_generation_state_from_disk(account.id)
        if state.active_generation_id is not None:
            return self.get_generation_profile_path(
                account.id,
                state.active_generation_id,
            )
        return self.get_profile_path(account.id)

    def set_active_account(self, account_id: str) -> AccountMeta | None:
        """设置活跃账号，返回账号元数据或 None（如果不存在）。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        if safe_account_id not in registry.accounts:
            return None
        registry.active_account_id = safe_account_id
        now = datetime.now(timezone.utc).isoformat()
        registry.accounts[safe_account_id].last_used = now
        self._save_registry(registry)
        return registry.accounts[safe_account_id]

    def save_account(
        self,
        name: str,
        email: str | None,
        storage_state: dict[str, Any],
        account_id: str | None = None,
    ) -> AccountMeta:
        """保存新账号。"""
        if account_id is not None:
            account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        now = datetime.now(timezone.utc).isoformat()
        created_at = now
        if account_id is None and email:
            for acc in registry.accounts.values():
                if acc.email == email:
                    account_id = acc.id
                    created_at = acc.created_at
                    break

        if account_id is None:
            account_id = _generate_account_id()
        account_id = _validate_account_id(account_id)
        self._ensure_account_identifier_available(registry, account_id)

        meta = AccountMeta(
            id=account_id,
            name=name,
            email=email,
            created_at=created_at,
            last_used=now,
        )
        account_dir = self._account_dir(account_id)
        account_dir.mkdir(parents=True, exist_ok=True)
        # 写入 auth.json
        _atomic_write_json(account_dir / "auth.json", storage_state)
        # 写入 meta.json
        _atomic_write_json(account_dir / "meta.json", meta.to_dict())
        # 更新注册表
        registry.accounts[account_id] = meta
        if registry.active_account_id is None:
            registry.active_account_id = account_id
        self._save_registry(registry)
        return meta

    def delete_account(self, account_id: str) -> bool:
        """删除账号，返回是否成功。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        if safe_account_id not in registry.accounts:
            return False
        # 删除目录
        account_dir = self._account_dir(safe_account_id)
        if account_dir.is_dir():
            shutil.rmtree(account_dir)
        # 从注册表移除
        del registry.accounts[safe_account_id]
        if registry.active_account_id == safe_account_id:
            registry.active_account_id = next(iter(registry.accounts), None)
        self._save_registry(registry)
        return True

    def update_account(self, account_id: str, name: str) -> AccountMeta | None:
        """更新账号名称。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        if safe_account_id not in registry.accounts:
            return None
        registry.accounts[safe_account_id].name = name
        # 同步更新 meta.json
        account_dir = self._account_dir(safe_account_id)
        meta_path = account_dir / "meta.json"
        if meta_path.exists():
            _atomic_write_json(
                meta_path,
                registry.accounts[safe_account_id].to_dict(),
            )
        self._save_registry(registry)
        return registry.accounts[safe_account_id]

    def set_account_identity(
        self,
        account_id: str,
        *,
        email: str | None,
        name: str | None = None,
    ) -> AccountMeta | None:
        """Attach an operator-visible identity to an existing account."""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        meta = registry.accounts.get(safe_account_id)
        if meta is None:
            return None
        meta.email = email
        if name:
            meta.name = name
        account_dir = self._account_dir(safe_account_id)
        account_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(account_dir / "meta.json", meta.to_dict())
        self._save_registry(registry)
        return meta

    def get_auth_path(self, account_id: str) -> Path | None:
        """获取指定账号的 auth.json 路径。"""
        return self.get_auth_path_optional(account_id, require_exists=True)

    def get_auth_path_optional(self, account_id: str, *, require_exists: bool = False) -> Path | None:
        """获取指定账号的 auth.json 路径，可选是否要求文件已存在。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        if safe_account_id not in registry.accounts:
            return None
        path = self._account_dir(safe_account_id) / "auth.json"
        if require_exists and not path.exists():
            return None
        return path

    def get_profile_path(self, account_id: str) -> Path | None:
        """获取指定账号的 profile 目录路径。"""
        safe_account_id = _validate_account_id(account_id)
        registry = self._load_registry()
        if safe_account_id not in registry.accounts:
            return None
        return self._account_dir(safe_account_id) / "profile"

    def get_generation_state(self, account_id: str) -> GenerationState | None:
        """Return generation pointers, including an empty state for legacy accounts."""
        safe_account_id = _validate_account_id(account_id)
        if self.get_account(safe_account_id) is None:
            return None
        return self._load_generation_state_from_disk(safe_account_id)

    def get_generation(
        self,
        account_id: str,
        generation_id: str,
    ) -> GenerationMeta | None:
        """Load immutable metadata for an existing generation."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        if self.get_account(safe_account_id) is None:
            return None
        return self._load_generation_meta_from_disk(
            safe_account_id,
            safe_generation_id,
        )

    def get_generation_auth_path(
        self,
        account_id: str,
        generation_id: str,
        *,
        require_exists: bool = False,
    ) -> Path | None:
        """Return a generation auth path without falling back to legacy auth."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        if self.get_generation(safe_account_id, safe_generation_id) is None:
            return None
        path = self._generation_dir(
            safe_account_id,
            safe_generation_id,
        ) / "auth.json"
        if require_exists and not path.is_file():
            return None
        return path

    def get_generation_profile_path(
        self,
        account_id: str,
        generation_id: str,
    ) -> Path | None:
        """Return the persistent browser profile directory for a generation."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        if self.get_generation(safe_account_id, safe_generation_id) is None:
            return None
        return self._generation_dir(
            safe_account_id,
            safe_generation_id,
        ) / "profile"

    def save_generation_auth(
        self,
        account_id: str,
        generation_id: str,
        storage_state: dict[str, Any],
    ) -> Path:
        """Atomically persist auth seed data for an existing generation."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        path = self.get_generation_auth_path(
            safe_account_id,
            safe_generation_id,
        )
        if path is None:
            raise GenerationNotFoundError("unknown generation for account")
        _atomic_write_json(path, storage_state)
        return path

    def prune_generations(
        self,
        account_id: str,
        *,
        protected_generation_ids: Iterable[str],
        expected_revision: int,
    ) -> tuple[str, ...]:
        """Delete verified orphans while honoring state and caller leases.

        The caller must provide every generation still in use by a runtime or
        provisioning job. The locked state pointers are always added to that
        set, so an incomplete caller set can never remove active, previous, or
        current-candidate storage.
        """

        safe_account_id = _validate_account_id(account_id)
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a non-negative integer")
        if isinstance(protected_generation_ids, (str, bytes)):
            raise InvalidIdentifierError(
                "protected generation identifiers must be an iterable"
            )
        try:
            protected = frozenset(
                _validate_generation_id(generation_id)
                for generation_id in protected_generation_ids
            )
        except InvalidIdentifierError:
            raise
        except Exception:
            raise InvalidIdentifierError(
                "protected generation identifiers must be an iterable"
            ) from None
        if self.get_account(safe_account_id) is None:
            raise KeyError("unknown account identifier")
        with self._generation_lock(safe_account_id):
            state = self._load_generation_state_from_disk(safe_account_id)
            if state.activation_revision != expected_revision:
                raise GenerationConflictError(
                    "generation state revision changed before cleanup"
                )
            return self._prune_generations_locked(
                safe_account_id,
                state,
                protected,
            )

    def create_generation(
        self,
        account_id: str,
        generation_id: str | None = None,
        *,
        auth_state: dict[str, Any] | None = None,
        fingerprint_key: str | None = None,
        proxy_ref: str | None = None,
        producer: str | None = None,
        source_readiness: str | None = None,
    ) -> GenerationMeta:
        """Create an isolated candidate generation and atomically publish its pointer."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(
            _generate_generation_id() if generation_id is None else generation_id
        )
        safe_source_readiness = _validate_source_readiness(source_readiness)
        if (
            producer == _PROFILE_BUNDLE_IMPORT_PRODUCER
            and safe_source_readiness is None
        ):
            raise ValueError(
                "imported generation source readiness is required"
            )
        if self.get_account(safe_account_id) is None:
            raise KeyError("unknown account identifier")
        self._ensure_generation_identifier_available(
            safe_account_id,
            safe_generation_id,
        )

        with self._generation_lock(safe_account_id):
            # Recheck under the process lock to close the create/create race.
            self._ensure_generation_identifier_available(
                safe_account_id,
                safe_generation_id,
            )
            generation_dir = self._generation_dir(
                safe_account_id,
                safe_generation_id,
            )

            meta = GenerationMeta(
                generation_id=safe_generation_id,
                account_id=safe_account_id,
                created_at=_utc_now(),
                fingerprint_key=fingerprint_key,
                proxy_ref=proxy_ref,
                producer=producer,
                source_readiness=safe_source_readiness,
            )
            generation_dir.mkdir(parents=True)
            try:
                (generation_dir / "profile").mkdir()
                _atomic_write_json(
                    generation_dir / self._GENERATION_MANIFEST_FILE,
                    meta.to_dict(),
                )
                if auth_state is not None:
                    _atomic_write_json(generation_dir / "auth.json", auth_state)

                state = self._load_generation_state_from_disk(safe_account_id)
                next_state = GenerationState(
                    candidate_generation_id=safe_generation_id,
                    active_generation_id=state.active_generation_id,
                    previous_generation_id=state.previous_generation_id,
                    activation_revision=state.activation_revision + 1,
                    # Candidate identity belongs exclusively to its immutable
                    # manifest. State identity must continue describing active.
                    fingerprint_key=state.fingerprint_key,
                    proxy_ref=state.proxy_ref,
                    updated_at=_utc_now(),
                )
                self._save_generation_state(safe_account_id, next_state)
            except BaseException:
                # A write can theoretically report failure after replacement.
                # Only remove the unpublished directory when the authoritative
                # state can be re-read and proves it is not referenced.
                try:
                    persisted_state = self._load_generation_state_from_disk(
                        safe_account_id
                    )
                except Exception:
                    raise GenerationCleanupError(
                        "generation publish outcome could not be verified safely"
                    ) from None
                if not self._state_references_generation(
                    persisted_state,
                    safe_generation_id,
                ):
                    self._remove_generation_locked(
                        safe_account_id,
                        safe_generation_id,
                        require_manifest=False,
                    )
                raise
            return meta

    def activate_generation(
        self,
        account_id: str,
        generation_id: str,
        *,
        expected_revision: int,
    ) -> GenerationState:
        """CAS the active pointer to a validated candidate generation."""
        safe_account_id = _validate_account_id(account_id)
        safe_generation_id = _validate_generation_id(generation_id)
        if self.get_account(safe_account_id) is None:
            raise KeyError("unknown account identifier")

        with self._generation_lock(safe_account_id):
            state = self._load_generation_state_from_disk(safe_account_id)
            if state.activation_revision != expected_revision:
                raise GenerationConflictError(
                    "generation state revision changed before activation"
                )
            meta = self.get_generation(safe_account_id, safe_generation_id)
            if meta is None:
                raise GenerationNotFoundError("unknown generation for account")
            if meta.source_readiness in PROFILE_BUNDLE_BLOCKED_BUILD_READINESS_VALUES:
                raise GenerationNotReadyError(
                    "generation source readiness does not permit activation"
                )
            if meta.source_readiness not in {
                None,
                PROFILE_BUNDLE_BUILD_READINESS_PASSED,
            }:
                # The manifest loader already rejects unknown values. Keep the
                # promotion boundary independently fail-closed if that changes.
                raise GenerationNotReadyError(
                    "generation source readiness does not permit activation"
                )
            if state.active_generation_id == safe_generation_id:
                return state

            next_state = GenerationState(
                candidate_generation_id=(
                    None
                    if state.candidate_generation_id == safe_generation_id
                    else state.candidate_generation_id
                ),
                active_generation_id=safe_generation_id,
                previous_generation_id=state.active_generation_id,
                activation_revision=state.activation_revision + 1,
                # Active runtime identity must always follow the generation
                # being promoted.  The state may currently describe a newer
                # candidate created by another writer.
                fingerprint_key=meta.fingerprint_key,
                proxy_ref=meta.proxy_ref,
                updated_at=_utc_now(),
            )
            self._save_generation_state(safe_account_id, next_state)
            return next_state

    def rollback_generation(
        self,
        account_id: str,
        *,
        expected_revision: int,
    ) -> GenerationState:
        """CAS the active pointer back to the immediately previous generation."""
        safe_account_id = _validate_account_id(account_id)
        if self.get_account(safe_account_id) is None:
            raise KeyError("unknown account identifier")

        with self._generation_lock(safe_account_id):
            state = self._load_generation_state_from_disk(safe_account_id)
            if state.activation_revision != expected_revision:
                raise GenerationConflictError(
                    "generation state revision changed before rollback"
                )
            rollback_target = state.previous_generation_id
            if rollback_target is None:
                raise GenerationNotFoundError("account has no previous generation")
            rollback_meta = self.get_generation(safe_account_id, rollback_target)
            if rollback_meta is None:
                raise GenerationNotFoundError(
                    "previous generation does not exist"
                )

            next_state = GenerationState(
                candidate_generation_id=None,
                active_generation_id=rollback_target,
                previous_generation_id=state.active_generation_id,
                activation_revision=state.activation_revision + 1,
                fingerprint_key=rollback_meta.fingerprint_key,
                proxy_ref=rollback_meta.proxy_ref,
                updated_at=_utc_now(),
            )
            self._save_generation_state(safe_account_id, next_state)
            return next_state
