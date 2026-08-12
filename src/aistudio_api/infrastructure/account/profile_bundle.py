"""Encrypted, portable persistent-profile bundles for managed enrollment.

Only profiles produced by the same Linux CloakBrowser runtime are accepted.
Native Windows, macOS, Roxy, and arbitrary Chromium user-data directories are
intentionally rejected: their cookie encryption, browser build, fingerprint,
and filesystem semantics are not a supported portability boundary.

The on-disk format is ``magic || nonce || ciphertext || tag``.  The ciphertext
is a gzip-compressed streaming tar archive and AES-256-GCM binds the account ID
as additional authenticated data.  Neither the manifest (which may contain a
proxy URL) nor an unencrypted tar is ever written to disk.  Import first
authenticates the complete ciphertext, then extracts through a second bounded
stream into a private staging directory and atomically publishes it.
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import re
import secrets
import shutil
import stat
import tarfile
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Final, Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


PROFILE_BUNDLE_SCHEMA: Final = 2
PROFILE_BUNDLE_LEGACY_SCHEMA: Final = 1
PROFILE_BUNDLE_MAGIC: Final = b"AISPGPB1"
PROFILE_BUNDLE_KEY_BYTES: Final = 32
PROFILE_BUNDLE_NONCE_BYTES: Final = 12
PROFILE_BUNDLE_TAG_BYTES: Final = 16
DEFAULT_MAX_BUNDLE_BYTES: Final = 512 * 1024 * 1024
DEFAULT_MAX_UNPACKED_BYTES: Final = 512 * 1024 * 1024
DEFAULT_MAX_PROFILE_FILES: Final = 10_000
DEFAULT_MAX_PROFILE_MEMBERS: Final = 20_000
DEFAULT_MAX_MEMBER_BYTES: Final = 256 * 1024 * 1024
_MANIFEST_NAME: Final = "bundle.json"
_PROFILE_PREFIX: Final = "profile"
_STREAM_CHUNK_BYTES: Final = 1024 * 1024
_MAX_MANIFEST_BYTES: Final = 64 * 1024
_MAX_PATH_DEPTH: Final = 64
_TAR_MEMBER_OVERHEAD_BYTES: Final = 4096
_TAR_FIXED_OVERHEAD_BYTES: Final = 1024 * 1024
_ACCOUNT_ID_RE: Final = re.compile(r"^acc_[0-9a-f]{64}$")
_FINGERPRINT_KEY_RE: Final = re.compile(r"^fp_[0-9a-f]{64}$")
_VERSION_RE: Final = re.compile(r"^[0-9]+(?:\.[0-9]+){2,4}$")
_WRAPPER_VERSION_RE: Final = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
_PLATFORM_RE: Final = re.compile(r"^linux-(?:amd64|arm64)$")
_ROOT_SINGLETON_NAMES: Final = frozenset(
    {"SingletonCookie", "SingletonLock", "SingletonSocket"}
)
PROFILE_BUNDLE_BUILD_READINESS_PASSED: Final = "passed"
PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED: Final = (
    "project_api_key_required"
)
PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED: Final = (
    "restarted_profile_probe_generate_botguard_failed"
)
PROFILE_BUNDLE_BUILD_READINESS_VALUES: Final = frozenset(
    {
        PROFILE_BUNDLE_BUILD_READINESS_PASSED,
        PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
        PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    }
)
PROFILE_BUNDLE_BLOCKED_BUILD_READINESS_VALUES: Final = frozenset(
    PROFILE_BUNDLE_BUILD_READINESS_VALUES
    - {PROFILE_BUNDLE_BUILD_READINESS_PASSED}
)


class ProfileBundleError(RuntimeError):
    """Base class with deliberately static, non-secret public messages."""


class InvalidProfileBundle(ProfileBundleError, ValueError):
    """The bundle, key, manifest, archive, or source profile is invalid."""


class IncompatibleProfileBundle(ProfileBundleError):
    """The producer browser runtime is not byte-compatible with the consumer."""


@dataclass(frozen=True, slots=True)
class ProfileRuntimeDescriptor:
    """Non-secret browser build identity required for exact portability."""

    platform: str
    browser_version: str
    wrapper_version: str

    def __post_init__(self) -> None:
        _validate_runtime_descriptor(self)


@dataclass(frozen=True, slots=True)
class ProfileBundleManifest:
    """Authenticated bundle metadata; proxy material is excluded from repr."""

    schema: int
    account_id: str
    created_at: str
    browser_engine: str
    browser_platform: str
    browser_version: str
    wrapper_version: str
    fingerprint_key: str
    build_readiness: str = PROFILE_BUNDLE_BUILD_READINESS_PASSED
    proxy_url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _validate_manifest_schema_and_readiness(
            self.schema,
            self.build_readiness,
        )

    def to_dict(self) -> dict[str, object]:
        """Return the authenticated private manifest, including its proxy URL."""

        document = asdict(self)
        if self.schema == PROFILE_BUNDLE_LEGACY_SCHEMA:
            # Schema 1 predates readiness and is defined to mean only `passed`.
            document.pop("build_readiness")
        return document


@dataclass(frozen=True, slots=True)
class ProfileBundleSummary:
    """Safe result returned after export or authenticated extraction."""

    account_id: str
    file_count: int
    unpacked_bytes: int
    runtime: ProfileRuntimeDescriptor


@dataclass(frozen=True, slots=True)
class ExtractedProfileBundle:
    """Authenticated import material; proxy and filesystem path stay out of repr."""

    manifest: ProfileBundleManifest = field(repr=False)
    profile_dir: Path = field(repr=False)
    file_count: int
    unpacked_bytes: int


@dataclass(frozen=True, slots=True)
class _SourceEntry:
    path: Path
    relative_name: str
    is_dir: bool
    size: int
    device: int
    inode: int


@dataclass(slots=True)
class _PathNode:
    rendered: str
    is_dir: bool
    explicit: bool


class _PortablePathRegistry:
    """Reject exact, casefold, normalization, ancestor, and type conflicts."""

    def __init__(self, *, source: bool) -> None:
        self._nodes: dict[str, _PathNode] = {}
        self._source = source

    def add(self, value: str, *, is_dir: bool) -> str:
        parts = _portable_path_parts(value, source=self._source)
        rendered_parts: list[str] = []
        collision_parts: list[str] = []
        for index, part in enumerate(parts):
            rendered_parts.append(part)
            collision_parts.append(unicodedata.normalize("NFC", part).casefold())
            rendered = "/".join(rendered_parts)
            collision_key = "/".join(collision_parts)
            final = index == len(parts) - 1
            node_is_dir = is_dir if final else True
            existing = self._nodes.get(collision_key)
            if existing is None:
                self._nodes[collision_key] = _PathNode(
                    rendered=rendered,
                    is_dir=node_is_dir,
                    explicit=final,
                )
                continue
            if existing.rendered != rendered:
                self._conflict()
            if final:
                if existing.explicit or existing.is_dir != node_is_dir:
                    self._conflict()
                existing.explicit = True
            elif not existing.is_dir:
                self._conflict()
        return "/".join(parts)

    def _conflict(self) -> None:
        if self._source:
            raise InvalidProfileBundle("profile paths conflict")
        raise InvalidProfileBundle("profile bundle paths conflict")


def load_profile_bundle_key(value: str | bytes) -> bytes:
    """Decode an exact 32-byte key without accepting ambiguous encodings."""

    if isinstance(value, bytes):
        key = bytes(value)
    elif isinstance(value, str):
        try:
            key = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise InvalidProfileBundle("profile bundle key is invalid") from None
    else:
        raise InvalidProfileBundle("profile bundle key is invalid")
    if len(key) != PROFILE_BUNDLE_KEY_BYTES:
        raise InvalidProfileBundle("profile bundle key is invalid")
    return key


def current_cloak_runtime_descriptor() -> ProfileRuntimeDescriptor:
    """Return the installed runtime identity without paths, keys, or launching.

    ``cloakbrowser.binary_info()`` only inspects package configuration and the
    local binary cache.  Requiring its ``installed`` bit prevents a package
    default or version marker from being mistaken for the exact executable
    that produced or will consume a profile.
    """

    try:
        import cloakbrowser

        binary = cloakbrowser.binary_info()
        platform_name = {
            "linux-x64": "linux-amd64",
            "linux-amd64": "linux-amd64",
            "linux-arm64": "linux-arm64",
        }.get(binary.get("platform"))
        browser_version = binary.get("version")
        wrapper_version = cloakbrowser.__version__
        binary_path = binary.get("binary_path")
        if (
            os.environ.get("CLOAKBROWSER_BINARY_PATH") not in (None, "")
            or binary.get("installed") is not True
            or platform_name is None
            or not isinstance(browser_version, str)
            or not isinstance(wrapper_version, str)
            or not isinstance(binary_path, str)
            or not Path(binary_path).is_file()
            or not os.access(binary_path, os.X_OK)
        ):
            raise ValueError
        return ProfileRuntimeDescriptor(
            platform=platform_name,
            browser_version=browser_version,
            wrapper_version=wrapper_version,
        )
    except (ImportError, AttributeError, TypeError, ValueError):
        raise IncompatibleProfileBundle(
            "an installed exact Linux CloakBrowser runtime is required"
        ) from None


class ProfileBundleCodec:
    """Create and consume encrypted profile bundles with bounded resources."""

    def __init__(
        self,
        key: bytes,
        *,
        max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
        max_unpacked_bytes: int = DEFAULT_MAX_UNPACKED_BYTES,
        max_files: int = DEFAULT_MAX_PROFILE_FILES,
        max_members: int = DEFAULT_MAX_PROFILE_MEMBERS,
        max_member_bytes: int = DEFAULT_MAX_MEMBER_BYTES,
    ) -> None:
        self._key = load_profile_bundle_key(key)
        self._max_bundle_bytes = _positive_limit(max_bundle_bytes)
        self._max_unpacked_bytes = _positive_limit(max_unpacked_bytes)
        self._max_files = _positive_limit(max_files)
        self._max_members = _positive_limit(max_members)
        self._max_member_bytes = _positive_limit(max_member_bytes)
        if self._max_files > self._max_members:
            raise InvalidProfileBundle("profile bundle limit is invalid")
        self._max_tar_stream_bytes = (
            self._max_unpacked_bytes
            + ((self._max_members + 2) * _TAR_MEMBER_OVERHEAD_BYTES)
            + _TAR_FIXED_OVERHEAD_BYTES
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def export(
        self,
        output_path: Path,
        *,
        account_id: str,
        profile_dir: Path,
        fingerprint_key: str,
        proxy_url: str | None,
        runtime: ProfileRuntimeDescriptor,
        build_readiness: str = PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    ) -> ProfileBundleSummary:
        """Cleanly archive and stream-encrypt one stopped Linux profile."""

        safe_account_id = _validate_account_id(account_id)
        safe_fingerprint = _validate_fingerprint_key(fingerprint_key)
        _validate_proxy_url_shape(proxy_url)
        _validate_runtime_descriptor(runtime)
        safe_build_readiness = _validate_build_readiness(build_readiness)
        source = _validate_source_profile(profile_dir)
        output = _validate_output_path(output_path)
        if _is_relative_to(output, source):
            raise InvalidProfileBundle("profile bundle output is invalid")

        entries, total_bytes, file_count = self._scan_source_profile(source)
        manifest = ProfileBundleManifest(
            schema=PROFILE_BUNDLE_SCHEMA,
            account_id=safe_account_id,
            created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            browser_engine="cloakbrowser-chromium",
            browser_platform=runtime.platform,
            browser_version=runtime.browser_version,
            wrapper_version=runtime.wrapper_version,
            fingerprint_key=safe_fingerprint,
            build_readiness=safe_build_readiness,
            proxy_url=proxy_url,
        )

        temp_output: Path | None = None
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            temp_output = _secure_temp_path(output.parent, suffix=".bundle")
            self._write_encrypted_bundle(
                temp_output,
                source=source,
                entries=entries,
                manifest=manifest,
                account_id=safe_account_id,
            )
            os.replace(temp_output, output)
            _fsync_directory(output.parent)
        except ProfileBundleError:
            raise
        except OSError:
            raise InvalidProfileBundle("profile bundle export failed") from None
        finally:
            if temp_output is not None:
                _secure_unlink(temp_output)

        return ProfileBundleSummary(
            account_id=safe_account_id,
            file_count=file_count,
            unpacked_bytes=total_bytes,
            runtime=runtime,
        )

    def extract(
        self,
        bundle_path: Path,
        destination_dir: Path,
        *,
        expected_account_id: str,
        expected_fingerprint_key: str,
        expected_runtime: ProfileRuntimeDescriptor,
    ) -> ExtractedProfileBundle:
        """Authenticate and atomically extract into a previously absent path."""

        safe_account_id = _validate_account_id(expected_account_id)
        safe_fingerprint = _validate_fingerprint_key(expected_fingerprint_key)
        _validate_runtime_descriptor(expected_runtime)
        bundle = _validate_bundle_path(bundle_path, self._max_bundle_bytes)
        destination = _validate_destination_path(destination_dir)

        # GCM emits plaintext before tag verification.  A full discard pass keeps
        # malformed unauthenticated bytes away from gzip/tar parsers.
        self._authenticate_bundle(bundle, account_id=safe_account_id)

        staging: Path | None = None
        published = False
        try:
            staging = _secure_temp_directory(destination.parent)
            profile_dir = staging / _PROFILE_PREFIX
            profile_dir.mkdir(mode=0o700)
            manifest, file_count, total_bytes = self._extract_authenticated_stream(
                bundle,
                profile_dir=profile_dir,
                expected_account_id=safe_account_id,
                expected_fingerprint_key=safe_fingerprint,
                expected_runtime=expected_runtime,
            )
            _fsync_tree_directories(staging)
            if destination.exists() or destination.is_symlink():
                raise InvalidProfileBundle("profile destination must not exist")
            os.rename(staging, destination)
            published = True
            _fsync_directory(destination.parent)
        except ProfileBundleError:
            raise
        except OSError:
            raise InvalidProfileBundle("profile bundle extraction failed") from None
        finally:
            if staging is not None and not published:
                shutil.rmtree(staging, ignore_errors=True)

        return ExtractedProfileBundle(
            manifest=manifest,
            profile_dir=destination / _PROFILE_PREFIX,
            file_count=file_count,
            unpacked_bytes=total_bytes,
        )

    def _scan_source_profile(
        self,
        source: Path,
    ) -> tuple[list[_SourceEntry], int, int]:
        entries: list[_SourceEntry] = []
        registry = _PortablePathRegistry(source=True)
        total_bytes = 0
        file_count = 0
        try:
            source_info = source.lstat()
        except OSError:
            raise InvalidProfileBundle("profile source is invalid") from None
        pending = [(source, source_info.st_dev, source_info.st_ino)]
        try:
            while pending:
                directory, expected_device, expected_inode = pending.pop()
                descriptor = _open_stable_source_directory(
                    directory,
                    device=expected_device,
                    inode=expected_inode,
                )
                children: list[tuple[Path, int, int]] = []
                try:
                    with os.scandir(descriptor) as iterator:
                        for directory_entry in iterator:
                            path = directory / directory_entry.name
                            relative = path.relative_to(source)
                            safe_name = _validate_relative_profile_path(relative)
                            if (
                                len(relative.parts) == 1
                                and relative.name in _ROOT_SINGLETON_NAMES
                            ):
                                raise InvalidProfileBundle(
                                    "profile is not cleanly closed"
                                )
                            info = directory_entry.stat(follow_symlinks=False)
                            mode = info.st_mode
                            if stat.S_ISLNK(mode) or not (
                                stat.S_ISDIR(mode) or stat.S_ISREG(mode)
                            ):
                                raise InvalidProfileBundle(
                                    "profile contains unsupported entries"
                                )
                            is_dir = stat.S_ISDIR(mode)
                            safe_name = registry.add(safe_name, is_dir=is_dir)
                            if len(entries) >= self._max_members:
                                raise InvalidProfileBundle(
                                    "profile exceeds bundle limits"
                                )
                            size = 0 if is_dir else info.st_size
                            if not is_dir:
                                file_count += 1
                                if (
                                    file_count > self._max_files
                                    or size > self._max_member_bytes
                                ):
                                    raise InvalidProfileBundle(
                                        "profile exceeds bundle limits"
                                    )
                                total_bytes += size
                                if total_bytes > self._max_unpacked_bytes:
                                    raise InvalidProfileBundle(
                                        "profile exceeds bundle limits"
                                    )
                            entries.append(
                                _SourceEntry(
                                    path=path,
                                    relative_name=safe_name,
                                    is_dir=is_dir,
                                    size=size,
                                    device=info.st_dev,
                                    inode=info.st_ino,
                                )
                            )
                            if is_dir:
                                children.append((path, info.st_dev, info.st_ino))
                finally:
                    os.close(descriptor)
                pending.extend(reversed(children))
        except InvalidProfileBundle:
            raise
        except OSError:
            raise InvalidProfileBundle("profile source is invalid") from None

        if file_count == 0:
            raise InvalidProfileBundle("profile is empty")
        return entries, total_bytes, file_count

    def _write_encrypted_bundle(
        self,
        output_path: Path,
        *,
        source: Path,
        entries: Iterable[_SourceEntry],
        manifest: ProfileBundleManifest,
        account_id: str,
    ) -> None:
        nonce = secrets.token_bytes(PROFILE_BUNDLE_NONCE_BYTES)
        encryptor = Cipher(
            algorithms.AES(self._key),
            modes.GCM(nonce),
        ).encryptor()
        encryptor.authenticate_additional_data(_bundle_aad(account_id))

        try:
            with output_path.open("wb") as raw_output:
                limited = _LimitedWriter(raw_output, self._max_bundle_bytes)
                limited.write(PROFILE_BUNDLE_MAGIC)
                limited.write(nonce)
                encrypted = _EncryptingWriter(limited, encryptor)
                self._write_archive_stream(
                    encrypted,
                    source=source,
                    entries=entries,
                    manifest=manifest,
                )
                encrypted.finalize()
                limited.write(encryptor.tag)
                raw_output.flush()
                os.fsync(raw_output.fileno())
            os.chmod(output_path, 0o600)
        except InvalidProfileBundle:
            raise
        except (OSError, tarfile.TarError):
            raise InvalidProfileBundle("profile bundle export failed") from None

    @staticmethod
    def _write_archive_stream(
        encrypted: "_EncryptingWriter",
        *,
        source: Path,
        entries: Iterable[_SourceEntry],
        manifest: ProfileBundleManifest,
    ) -> None:
        manifest_bytes = (
            json.dumps(
                manifest.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
            raise InvalidProfileBundle("profile bundle manifest is invalid")

        with tarfile.open(
            fileobj=encrypted,
            mode="w|gz",
            format=tarfile.PAX_FORMAT,
            bufsize=_STREAM_CHUNK_BYTES,
        ) as tar:
            manifest_info = tarfile.TarInfo(_MANIFEST_NAME)
            manifest_info.size = len(manifest_bytes)
            manifest_info.mode = 0o600
            manifest_info.mtime = 0
            tar.addfile(manifest_info, io.BytesIO(manifest_bytes))
            for entry in entries:
                _verify_source_entry(entry)
                archive_name = f"{_PROFILE_PREFIX}/{entry.relative_name}"
                info = tarfile.TarInfo(archive_name + ("/" if entry.is_dir else ""))
                info.mode = 0o700 if entry.is_dir else 0o600
                info.mtime = 0
                if entry.is_dir:
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                    continue
                info.size = entry.size
                with _open_stable_source_file(entry) as handle:
                    tar.addfile(info, handle)

    def _authenticate_bundle(self, bundle_path: Path, *, account_id: str) -> None:
        reader = self._open_decrypting_reader(bundle_path, account_id=account_id)
        try:
            while reader.read(_STREAM_CHUNK_BYTES):
                pass
        except InvalidTag:
            raise InvalidProfileBundle("profile bundle authentication failed") from None
        except OSError:
            raise InvalidProfileBundle("profile bundle is invalid") from None
        finally:
            reader.close()

    def _open_decrypting_reader(
        self,
        bundle_path: Path,
        *,
        account_id: str,
    ) -> "_DecryptingReader":
        source: BinaryIO | None = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(bundle_path, flags)
            source = os.fdopen(descriptor, "rb")
            info = os.fstat(source.fileno())
            size = info.st_size
            minimum = (
                len(PROFILE_BUNDLE_MAGIC)
                + PROFILE_BUNDLE_NONCE_BYTES
                + PROFILE_BUNDLE_TAG_BYTES
                + 1
            )
            if (
                not stat.S_ISREG(info.st_mode)
                or size < minimum
                or size > self._max_bundle_bytes
            ):
                raise InvalidProfileBundle("profile bundle is invalid")
            if _read_exact(source, len(PROFILE_BUNDLE_MAGIC)) != PROFILE_BUNDLE_MAGIC:
                raise InvalidProfileBundle("profile bundle is invalid")
            nonce = _read_exact(source, PROFILE_BUNDLE_NONCE_BYTES)
            source.seek(-PROFILE_BUNDLE_TAG_BYTES, os.SEEK_END)
            tag = _read_exact(source, PROFILE_BUNDLE_TAG_BYTES)
            ciphertext_start = len(PROFILE_BUNDLE_MAGIC) + PROFILE_BUNDLE_NONCE_BYTES
            ciphertext_bytes = size - ciphertext_start - PROFILE_BUNDLE_TAG_BYTES
            source.seek(ciphertext_start)
            decryptor = Cipher(
                algorithms.AES(self._key),
                modes.GCM(nonce, tag),
            ).decryptor()
            decryptor.authenticate_additional_data(_bundle_aad(account_id))
            return _DecryptingReader(source, decryptor, ciphertext_bytes)
        except InvalidProfileBundle:
            if source is not None:
                source.close()
            raise
        except (OSError, EOFError):
            if source is not None:
                source.close()
            raise InvalidProfileBundle("profile bundle is invalid") from None

    def _extract_authenticated_stream(
        self,
        bundle_path: Path,
        *,
        profile_dir: Path,
        expected_account_id: str,
        expected_fingerprint_key: str,
        expected_runtime: ProfileRuntimeDescriptor,
    ) -> tuple[ProfileBundleManifest, int, int]:
        reader = self._open_decrypting_reader(
            bundle_path,
            account_id=expected_account_id,
        )
        registry = _PortablePathRegistry(source=False)
        manifest: ProfileBundleManifest | None = None
        total_bytes = 0
        file_count = 0
        member_count = 0
        try:
            gzip_reader = gzip.GzipFile(fileobj=reader, mode="rb")
            bounded_archive = _BoundedReader(
                gzip_reader,
                maximum=self._max_tar_stream_bytes,
            )
            with tarfile.open(
                fileobj=bounded_archive,
                mode="r|",
                bufsize=_STREAM_CHUNK_BYTES,
            ) as tar:
                for archive_index, member in enumerate(tar):
                    normalized = _validate_archive_member(member)
                    normalized = registry.add(normalized, is_dir=member.isdir())
                    if archive_index == 0:
                        if normalized != _MANIFEST_NAME or not member.isfile():
                            raise InvalidProfileBundle(
                                "profile bundle manifest is invalid"
                            )
                        if member.size > _MAX_MANIFEST_BYTES:
                            raise InvalidProfileBundle(
                                "profile bundle manifest is invalid"
                            )
                        extracted = tar.extractfile(member)
                        if extracted is None:
                            raise InvalidProfileBundle(
                                "profile bundle manifest is invalid"
                            )
                        raw_manifest = _read_exact(extracted, member.size)
                        if extracted.read(1):
                            raise InvalidProfileBundle(
                                "profile bundle manifest is invalid"
                            )
                        manifest = _parse_manifest(raw_manifest)
                        _validate_manifest_compatibility(
                            manifest,
                            expected_account_id=expected_account_id,
                            expected_fingerprint_key=expected_fingerprint_key,
                            expected_runtime=expected_runtime,
                        )
                        continue

                    if manifest is None or not normalized.startswith(
                        f"{_PROFILE_PREFIX}/"
                    ):
                        raise InvalidProfileBundle(
                            "profile bundle contains invalid paths"
                        )
                    member_count += 1
                    if member_count > self._max_members:
                        raise InvalidProfileBundle("profile bundle exceeds limits")
                    if member.isfile():
                        file_count += 1
                        if (
                            file_count > self._max_files
                            or member.size > self._max_member_bytes
                        ):
                            raise InvalidProfileBundle("profile bundle exceeds limits")
                        total_bytes += member.size
                        if total_bytes > self._max_unpacked_bytes:
                            raise InvalidProfileBundle("profile bundle exceeds limits")
                    self._extract_member(tar, member, normalized, profile_dir)

            # Ensure the second pass also authenticates all bytes before publish.
            while reader.read(_STREAM_CHUNK_BYTES):
                pass
        except (InvalidProfileBundle, IncompatibleProfileBundle):
            raise
        except InvalidTag:
            raise InvalidProfileBundle("profile bundle authentication failed") from None
        except (tarfile.TarError, OSError, EOFError):
            raise InvalidProfileBundle("profile bundle archive is invalid") from None
        finally:
            reader.close()

        if manifest is None or file_count == 0:
            raise InvalidProfileBundle("profile bundle is incomplete")
        return manifest, file_count, total_bytes

    @staticmethod
    def _extract_member(
        tar: tarfile.TarFile,
        member: tarfile.TarInfo,
        normalized: str,
        profile_dir: Path,
    ) -> None:
        relative_parts = normalized.split("/")[1:]
        if not relative_parts:
            raise InvalidProfileBundle("profile bundle contains invalid paths")
        target = profile_dir.joinpath(*relative_parts)
        root = profile_dir.resolve()
        resolved = target.resolve()
        if resolved != root and root not in resolved.parents:
            raise InvalidProfileBundle("profile bundle contains invalid paths")
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(target, 0o700)
            return

        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        source = tar.extractfile(member)
        if source is None:
            raise InvalidProfileBundle("profile bundle archive is invalid")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(target, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as output:
                remaining = member.size
                while remaining:
                    chunk = source.read(min(_STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise InvalidProfileBundle(
                            "profile bundle archive is invalid"
                        )
                    output.write(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            _secure_unlink(target)
            raise
        os.chmod(target, 0o600)


class _LimitedWriter:
    def __init__(self, target: BinaryIO, maximum: int) -> None:
        self._target = target
        self._maximum = maximum
        self._written = 0

    def write(self, data: bytes) -> int:
        if self._written + len(data) > self._maximum:
            raise InvalidProfileBundle("profile bundle exceeds size limit")
        view = memoryview(data)
        while view:
            written = self._target.write(view)
            if written is None or written <= 0:
                raise OSError("short write")
            view = view[written:]
        self._written += len(data)
        return len(data)

    def flush(self) -> None:
        self._target.flush()


class _EncryptingWriter:
    """Minimal streaming file object consumed by ``tarfile``."""

    def __init__(self, target: _LimitedWriter, encryptor: object) -> None:
        self._target = target
        self._encryptor = encryptor
        self._position = 0
        self._finalized = False

    def write(self, data: bytes) -> int:
        if self._finalized:
            raise ValueError("writer is finalized")
        payload = bytes(data)
        encrypted = self._encryptor.update(payload)  # type: ignore[attr-defined]
        self._target.write(encrypted)
        self._position += len(payload)
        return len(payload)

    def tell(self) -> int:
        return self._position

    def flush(self) -> None:
        self._target.flush()

    def finalize(self) -> None:
        if self._finalized:
            return
        final = self._encryptor.finalize()  # type: ignore[attr-defined]
        self._target.write(final)
        self._finalized = True


class _DecryptingReader:
    """Forward-only GCM reader; authentication completes at ciphertext EOF."""

    def __init__(self, source: BinaryIO, decryptor: object, remaining: int) -> None:
        self._source = source
        self._decryptor = decryptor
        self._remaining = remaining
        self._buffer = bytearray()
        self._finalized = False
        self._closed = False

    def read(self, size: int = -1) -> bytes:
        if self._closed:
            raise ValueError("I/O operation on closed file")
        if size == 0:
            return b""
        read_all = size is None or size < 0
        wanted = None if read_all else size
        while (wanted is None or len(self._buffer) < wanted) and not self._finalized:
            if self._remaining:
                chunk = self._source.read(min(_STREAM_CHUNK_BYTES, self._remaining))
                if not chunk:
                    raise OSError("truncated encrypted stream")
                self._remaining -= len(chunk)
                self._buffer.extend(
                    self._decryptor.update(chunk)  # type: ignore[attr-defined]
                )
                continue
            self._buffer.extend(
                self._decryptor.finalize()  # type: ignore[attr-defined]
            )
            self._finalized = True
        if wanted is None:
            result = bytes(self._buffer)
            self._buffer.clear()
            return result
        result = bytes(self._buffer[:wanted])
        del self._buffer[:wanted]
        return result

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._source.close()


class _BoundedReader:
    """Limit decompressed tar bytes, including hidden PAX/GNU metadata."""

    def __init__(self, source: BinaryIO, *, maximum: int) -> None:
        self._source = source
        self._maximum = maximum
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        requested = _STREAM_CHUNK_BYTES if size is None or size < 0 else size
        chunk = self._source.read(min(requested, _STREAM_CHUNK_BYTES))
        self._read += len(chunk)
        if self._read > self._maximum:
            raise InvalidProfileBundle("profile bundle exceeds limits")
        return chunk


def _positive_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidProfileBundle("profile bundle limit is invalid")
    return value


def _validate_account_id(value: object) -> str:
    if not isinstance(value, str) or not _ACCOUNT_ID_RE.fullmatch(value):
        raise InvalidProfileBundle("profile bundle account identifier is invalid")
    return value


def _validate_fingerprint_key(value: object) -> str:
    if not isinstance(value, str) or not _FINGERPRINT_KEY_RE.fullmatch(value):
        raise InvalidProfileBundle("profile bundle fingerprint is invalid")
    return value


def _validate_runtime_descriptor(value: object) -> ProfileRuntimeDescriptor:
    if not isinstance(value, ProfileRuntimeDescriptor):
        raise InvalidProfileBundle("profile runtime descriptor is invalid")
    if not all(
        isinstance(item, str)
        for item in (value.platform, value.browser_version, value.wrapper_version)
    ) or (
        not _PLATFORM_RE.fullmatch(value.platform)
        or not _VERSION_RE.fullmatch(value.browser_version)
        or not _WRAPPER_VERSION_RE.fullmatch(value.wrapper_version)
    ):
        raise IncompatibleProfileBundle(
            "profile bundles require an exact Linux CloakBrowser runtime"
        )
    return value


def _validate_proxy_url_shape(value: object) -> None:
    if value is None:
        return
    try:
        encoded = value.encode("utf-8") if isinstance(value, str) else b""
    except UnicodeError:
        encoded = b""
    if (
        not isinstance(value, str)
        or not value
        or not encoded
        or len(encoded) > 4096
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise InvalidProfileBundle("profile bundle proxy is invalid")


def _validate_build_readiness(value: object) -> str:
    if (
        type(value) is not str
        or value not in PROFILE_BUNDLE_BUILD_READINESS_VALUES
    ):
        raise InvalidProfileBundle("profile bundle build readiness is invalid")
    return value


def _validate_manifest_schema_and_readiness(
    schema: object,
    build_readiness: object,
) -> None:
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise InvalidProfileBundle("profile bundle manifest is invalid")
    readiness = _validate_build_readiness(build_readiness)
    if schema == PROFILE_BUNDLE_LEGACY_SCHEMA:
        if readiness != PROFILE_BUNDLE_BUILD_READINESS_PASSED:
            raise InvalidProfileBundle("profile bundle manifest is invalid")
        return
    if schema != PROFILE_BUNDLE_SCHEMA:
        raise InvalidProfileBundle("profile bundle manifest is invalid")


def _validate_source_profile(value: Path) -> Path:
    if not isinstance(value, Path) or value.is_symlink() or not value.is_dir():
        raise InvalidProfileBundle("profile source is invalid")
    return value.resolve()


def _validate_output_path(value: Path) -> Path:
    if not isinstance(value, Path) or value.name in {"", ".", ".."}:
        raise InvalidProfileBundle("profile bundle output is invalid")
    if value.is_symlink() or (value.exists() and not value.is_file()):
        raise InvalidProfileBundle("profile bundle output is invalid")
    return value.resolve()


def _validate_bundle_path(value: Path, max_bytes: int) -> Path:
    if not isinstance(value, Path) or value.is_symlink() or not value.is_file():
        raise InvalidProfileBundle("profile bundle input is invalid")
    resolved = value.resolve()
    try:
        size = resolved.stat().st_size
    except OSError:
        raise InvalidProfileBundle("profile bundle input is invalid") from None
    if size > max_bytes:
        raise InvalidProfileBundle("profile bundle exceeds size limit")
    return resolved


def _validate_destination_path(value: Path) -> Path:
    if not isinstance(value, Path) or value.name in {"", ".", ".."}:
        raise InvalidProfileBundle("profile destination is invalid")
    if value.exists() or value.is_symlink():
        raise InvalidProfileBundle("profile destination must not exist")
    try:
        parent = value.parent.resolve()
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise InvalidProfileBundle("profile destination is invalid") from None
    return parent / value.name


def _validate_relative_profile_path(value: Path) -> str:
    if value.is_absolute() or not value.parts:
        raise InvalidProfileBundle("profile contains invalid paths")
    return "/".join(_portable_path_parts("/".join(value.parts), source=True))


def _portable_path_parts(value: str, *, source: bool) -> tuple[str, ...]:
    message = (
        "profile contains invalid paths"
        if source
        else "profile bundle contains invalid paths"
    )
    try:
        encoded = value.encode("utf-8") if isinstance(value, str) else b""
    except UnicodeError:
        encoded = b""
    if (
        not isinstance(value, str)
        or not encoded
        or len(encoded) > 1024
        or value.startswith("/")
        or "\\" in value
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise InvalidProfileBundle(message)
    parts = tuple(value.split("/"))
    try:
        invalid_part = any(
            part in {"", ".", ".."} or len(part.encode("utf-8")) > 255
            for part in parts
        )
    except UnicodeError:
        invalid_part = True
    if invalid_part or len(parts) > _MAX_PATH_DEPTH:
        raise InvalidProfileBundle(message)
    return parts


def _validate_archive_member(member: tarfile.TarInfo) -> str:
    name = member.name[:-1] if member.name.endswith("/") else member.name
    parts = _portable_path_parts(name, source=False)
    if not (member.isdir() or member.isfile()):
        raise InvalidProfileBundle("profile bundle contains unsupported entries")
    if member.linkname or member.issym() or member.islnk():
        raise InvalidProfileBundle("profile bundle contains unsupported entries")
    if member.size < 0 or (member.isdir() and member.size != 0):
        raise InvalidProfileBundle("profile bundle contains unsupported entries")
    return "/".join(parts)


def _parse_manifest(raw: bytes) -> ProfileBundleManifest:
    try:
        if len(raw) > _MAX_MANIFEST_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        legacy_fields = {
            "schema",
            "account_id",
            "created_at",
            "browser_engine",
            "browser_platform",
            "browser_version",
            "wrapper_version",
            "fingerprint_key",
            "proxy_url",
        }
        if not isinstance(data, dict):
            raise ValueError
        schema = data.get("schema")
        if (
            isinstance(schema, bool)
            or not isinstance(schema, int)
            or schema
            not in {PROFILE_BUNDLE_LEGACY_SCHEMA, PROFILE_BUNDLE_SCHEMA}
        ):
            raise ValueError
        if schema == PROFILE_BUNDLE_LEGACY_SCHEMA:
            if set(data) != legacy_fields:
                raise ValueError
            normalized_data = {
                **data,
                "build_readiness": PROFILE_BUNDLE_BUILD_READINESS_PASSED,
            }
        else:
            if set(data) != legacy_fields | {"build_readiness"}:
                raise ValueError
            normalized_data = data
        if (
            not isinstance(data["created_at"], str)
            or len(data["created_at"]) > 64
            or data["browser_engine"] != "cloakbrowser-chromium"
        ):
            raise ValueError
        manifest = ProfileBundleManifest(**normalized_data)
        _validate_account_id(manifest.account_id)
        _validate_fingerprint_key(manifest.fingerprint_key)
        _validate_proxy_url_shape(manifest.proxy_url)
        parsed_at = datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00"))
        if parsed_at.tzinfo is None or parsed_at.utcoffset() != timezone.utc.utcoffset(None):
            raise ValueError
        _validate_runtime_descriptor(
            ProfileRuntimeDescriptor(
                platform=manifest.browser_platform,
                browser_version=manifest.browser_version,
                wrapper_version=manifest.wrapper_version,
            )
        )
        return manifest
    except IncompatibleProfileBundle:
        raise InvalidProfileBundle("profile bundle manifest is invalid") from None
    except (AttributeError, TypeError, ValueError, UnicodeError):
        raise InvalidProfileBundle("profile bundle manifest is invalid") from None


def _validate_manifest_compatibility(
    manifest: ProfileBundleManifest,
    *,
    expected_account_id: str,
    expected_fingerprint_key: str,
    expected_runtime: ProfileRuntimeDescriptor,
) -> None:
    if (
        manifest.account_id != expected_account_id
        or manifest.fingerprint_key != expected_fingerprint_key
    ):
        raise InvalidProfileBundle("profile bundle identity does not match")
    actual = ProfileRuntimeDescriptor(
        platform=manifest.browser_platform,
        browser_version=manifest.browser_version,
        wrapper_version=manifest.wrapper_version,
    )
    if actual != expected_runtime:
        raise IncompatibleProfileBundle(
            "profile bundle browser runtime does not match"
        )


def _bundle_aad(account_id: str) -> bytes:
    return PROFILE_BUNDLE_MAGIC + b"\x00" + account_id.encode("ascii")


def _verify_source_entry(entry: _SourceEntry) -> None:
    try:
        info = entry.path.lstat()
    except OSError:
        raise InvalidProfileBundle("profile changed during export") from None
    if (
        info.st_dev != entry.device
        or info.st_ino != entry.inode
        or (entry.is_dir and not stat.S_ISDIR(info.st_mode))
        or (not entry.is_dir and not stat.S_ISREG(info.st_mode))
        or (not entry.is_dir and info.st_size != entry.size)
    ):
        raise InvalidProfileBundle("profile changed during export")


def _open_stable_source_directory(
    path: Path,
    *,
    device: int,
    inode: int,
) -> int:
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_DIRECTORY", 0)
        )
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_dev != device
            or info.st_ino != inode
        ):
            os.close(descriptor)
            raise InvalidProfileBundle("profile changed during export")
        return descriptor
    except InvalidProfileBundle:
        raise
    except OSError:
        raise InvalidProfileBundle("profile changed during export") from None


def _open_stable_source_file(entry: _SourceEntry) -> BinaryIO:
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(entry.path, flags)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_dev != entry.device
            or info.st_ino != entry.inode
            or info.st_size != entry.size
        ):
            os.close(descriptor)
            raise InvalidProfileBundle("profile changed during export")
        return os.fdopen(descriptor, "rb")
    except InvalidProfileBundle:
        raise
    except OSError:
        raise InvalidProfileBundle("profile changed during export") from None


def _read_exact(source: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = source.read(remaining)
        if not chunk:
            raise EOFError("truncated input")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _secure_temp_path(parent: Path, *, suffix: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_path = tempfile.mkstemp(
        prefix=".aispg-profile-",
        suffix=suffix,
        dir=parent,
    )
    os.close(descriptor)
    path = Path(raw_path)
    os.chmod(path, 0o600)
    return path


def _secure_temp_directory(parent: Path) -> Path:
    raw_path = tempfile.mkdtemp(prefix=".aispg-profile-", dir=parent)
    path = Path(raw_path)
    os.chmod(path, 0o700)
    return path


def _secure_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _fsync_directory(path: Path) -> None:
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _fsync_tree_directories(root: Path) -> None:
    directories = [root]
    directories.extend(path for path in root.rglob("*") if path.is_dir())
    for directory in reversed(directories):
        _fsync_directory(directory)


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


__all__ = [
    "DEFAULT_MAX_BUNDLE_BYTES",
    "DEFAULT_MAX_PROFILE_MEMBERS",
    "ExtractedProfileBundle",
    "IncompatibleProfileBundle",
    "InvalidProfileBundle",
    "PROFILE_BUNDLE_KEY_BYTES",
    "PROFILE_BUNDLE_BUILD_READINESS_PASSED",
    "PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED",
    "PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED",
    "PROFILE_BUNDLE_BUILD_READINESS_VALUES",
    "PROFILE_BUNDLE_BLOCKED_BUILD_READINESS_VALUES",
    "PROFILE_BUNDLE_LEGACY_SCHEMA",
    "PROFILE_BUNDLE_SCHEMA",
    "ProfileBundleCodec",
    "ProfileBundleError",
    "ProfileBundleManifest",
    "ProfileBundleSummary",
    "ProfileRuntimeDescriptor",
    "current_cloak_runtime_descriptor",
    "load_profile_bundle_key",
]
