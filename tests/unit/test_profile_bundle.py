from __future__ import annotations

import base64
import io
import json
import os
import stat
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from aistudio_api.infrastructure.account import profile_bundle as bundle_module
from aistudio_api.infrastructure.account.profile_bundle import (
    IncompatibleProfileBundle,
    InvalidProfileBundle,
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    PROFILE_BUNDLE_MAGIC,
    PROFILE_BUNDLE_SCHEMA,
    ProfileBundleCodec,
    ProfileBundleManifest,
    ProfileRuntimeDescriptor,
    current_cloak_runtime_descriptor,
    load_profile_bundle_key,
)


KEY = bytes(range(32))
OTHER_KEY = bytes(reversed(range(32)))
ACCOUNT_ID = "acc_" + "a" * 64
OTHER_ACCOUNT_ID = "acc_" + "b" * 64
FINGERPRINT_KEY = "fp_" + "c" * 64
OTHER_FINGERPRINT_KEY = "fp_" + "d" * 64
RUNTIME = ProfileRuntimeDescriptor(
    platform="linux-amd64",
    browser_version="146.0.7680.177.5",
    wrapper_version="0.5.6",
)
PROXY_URL = "socks5://synthetic-user:synthetic-password@proxy.invalid:1080"


def _make_profile(root: Path) -> Path:
    profile = root / "source-profile"
    (profile / "Default" / "Network").mkdir(parents=True)
    (profile / "Default" / "Network" / "Cookies").write_bytes(b"cookie-db")
    (profile / "Local State").write_text('{"synthetic":true}', encoding="utf-8")
    return profile


def _manifest(**updates: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema": 1,
        "account_id": ACCOUNT_ID,
        "created_at": "2026-08-10T00:00:00Z",
        "browser_engine": "cloakbrowser-chromium",
        "browser_platform": RUNTIME.platform,
        "browser_version": RUNTIME.browser_version,
        "wrapper_version": RUNTIME.wrapper_version,
        "fingerprint_key": FINGERPRINT_KEY,
        "proxy_url": PROXY_URL,
    }
    value.update(updates)
    return value


def _manifest_v2(
    build_readiness: object = PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    **updates: object,
) -> dict[str, object]:
    value = _manifest(
        schema=PROFILE_BUNDLE_SCHEMA,
        build_readiness=build_readiness,
    )
    value.update(updates)
    return value


def _tar_member(
    name: str,
    data: bytes = b"",
    *,
    member_type: bytes = tarfile.REGTYPE,
    linkname: str = "",
    declared_size: int | None = None,
) -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo(name)
    member.type = member_type
    member.linkname = linkname
    member.mode = 0o600
    if member_type == tarfile.DIRTYPE:
        member.mode = 0o700
        member.size = 0 if declared_size is None else declared_size
    else:
        member.size = len(data) if declared_size is None else declared_size
    return member, data


def _encrypted_bundle(
    path: Path,
    *,
    members: list[tuple[tarfile.TarInfo, bytes]] | None = None,
    manifest: dict[str, object] | None = None,
    account_id: str = ACCOUNT_ID,
    key: bytes = KEY,
) -> Path:
    manifest_bytes = json.dumps(
        _manifest() if manifest is None else manifest,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        manifest_member, _ = _tar_member("bundle.json", manifest_bytes)
        tar.addfile(manifest_member, io.BytesIO(manifest_bytes))
        for member, data in members or [_tar_member("profile/Default/Cookies", b"x")]:
            tar.addfile(member, io.BytesIO(data) if member.isfile() else None)
    nonce = b"\x17" * 12
    encrypted = AESGCM(key).encrypt(
        nonce,
        archive.getvalue(),
        bundle_module._bundle_aad(account_id),
    )
    path.write_bytes(PROFILE_BUNDLE_MAGIC + nonce + encrypted)
    return path


def _extract(codec: ProfileBundleCodec, bundle: Path, destination: Path):
    return codec.extract(
        bundle,
        destination,
        expected_account_id=ACCOUNT_ID,
        expected_fingerprint_key=FINGERPRINT_KEY,
        expected_runtime=RUNTIME,
    )


def _temporary_artifacts(parent: Path) -> list[Path]:
    return list(parent.glob(".aispg-profile-*"))


def test_round_trip_is_encrypted_private_and_does_not_extract_manifest(tmp_path: Path):
    profile = _make_profile(tmp_path)
    bundle = tmp_path / "profile.bundle"
    codec = ProfileBundleCodec(KEY)

    summary = codec.export(
        bundle,
        account_id=ACCOUNT_ID,
        profile_dir=profile,
        fingerprint_key=FINGERPRINT_KEY,
        proxy_url=PROXY_URL,
        runtime=RUNTIME,
    )

    raw = bundle.read_bytes()
    assert raw.startswith(PROFILE_BUNDLE_MAGIC)
    assert b"build_readiness" not in raw
    assert PROFILE_BUNDLE_BUILD_READINESS_PASSED.encode() not in raw
    assert PROXY_URL.encode() not in raw
    assert b"synthetic-password" not in raw
    assert b"cookie-db" not in raw
    assert summary.file_count == 2
    assert summary.unpacked_bytes == len(b"cookie-db") + len('{"synthetic":true}')
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o600

    destination = tmp_path / "imported"
    extracted = _extract(codec, bundle, destination)
    assert (extracted.profile_dir / "Default" / "Network" / "Cookies").read_bytes() == b"cookie-db"
    assert (extracted.profile_dir / "Local State").read_text() == '{"synthetic":true}'
    assert not (destination / "bundle.json").exists()
    assert extracted.manifest.proxy_url == PROXY_URL
    assert extracted.manifest.schema == PROFILE_BUNDLE_SCHEMA
    assert (
        extracted.manifest.build_readiness
        == PROFILE_BUNDLE_BUILD_READINESS_PASSED
    )
    assert PROXY_URL not in repr(extracted)
    assert PROXY_URL not in repr(extracted.manifest)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    assert stat.S_IMODE(extracted.profile_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(
        (extracted.profile_dir / "Default" / "Network" / "Cookies").stat().st_mode
    ) == 0o600
    assert not _temporary_artifacts(tmp_path)


@pytest.mark.parametrize(
    "build_readiness",
    [
        PROFILE_BUNDLE_BUILD_READINESS_PASSED,
        PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
        PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ],
)
def test_schema_two_round_trips_only_exact_authenticated_build_readiness(
    tmp_path: Path,
    build_readiness: str,
):
    profile = _make_profile(tmp_path)
    bundle = tmp_path / "profile.bundle"
    codec = ProfileBundleCodec(KEY)

    codec.export(
        bundle,
        account_id=ACCOUNT_ID,
        profile_dir=profile,
        fingerprint_key=FINGERPRINT_KEY,
        proxy_url=PROXY_URL,
        runtime=RUNTIME,
        build_readiness=build_readiness,
    )

    extracted = _extract(codec, bundle, tmp_path / "destination")
    assert extracted.manifest.schema == PROFILE_BUNDLE_SCHEMA
    assert extracted.manifest.build_readiness == build_readiness
    assert extracted.manifest.to_dict()["build_readiness"] == build_readiness


def test_schema_one_remains_passed_compatible_but_cannot_express_blocked(
    tmp_path: Path,
):
    codec = ProfileBundleCodec(KEY)
    legacy_bundle = _encrypted_bundle(tmp_path / "legacy.bundle")

    extracted = _extract(codec, legacy_bundle, tmp_path / "legacy")
    assert extracted.manifest.schema == 1
    assert (
        extracted.manifest.build_readiness
        == PROFILE_BUNDLE_BUILD_READINESS_PASSED
    )
    assert "build_readiness" not in extracted.manifest.to_dict()

    blocked_legacy = _encrypted_bundle(
        tmp_path / "blocked-legacy.bundle",
        manifest={
            **_manifest(),
            "build_readiness": (
                PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED
            ),
        },
    )
    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        _extract(codec, blocked_legacy, tmp_path / "blocked-legacy")


@pytest.mark.parametrize(
    "build_readiness",
    [
        "pass",
        "passed ",
        "project-api-key-required",
        "restarted_profile_probe_generate_botguard_fail",
        "unknown",
        True,
        None,
    ],
)
def test_schema_two_rejects_unknown_near_match_and_ambiguous_readiness(
    tmp_path: Path,
    build_readiness: object,
):
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        manifest=_manifest_v2(build_readiness),
    )
    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()


@pytest.mark.parametrize(
    "manifest",
    [
        {key: value for key, value in _manifest_v2().items() if key != "build_readiness"},
        {**_manifest_v2(), "build_readiness_extra": "passed"},
        _manifest(schema=3),
    ],
)
def test_schema_two_missing_extra_and_future_fields_fail_closed(
    tmp_path: Path,
    manifest: dict[str, object],
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle", manifest=manifest)
    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")


@pytest.mark.parametrize(
    "build_readiness",
    ["passed ", type("ReadinessSubclass", (str,), {})("passed")],
)
def test_export_rejects_non_exact_readiness_without_creating_bundle(
    tmp_path: Path,
    build_readiness: str,
):
    profile = _make_profile(tmp_path)
    output = tmp_path / "profile.bundle"
    with pytest.raises(InvalidProfileBundle, match="readiness is invalid"):
        ProfileBundleCodec(KEY).export(
            output,
            account_id=ACCOUNT_ID,
            profile_dir=profile,
            fingerprint_key=FINGERPRINT_KEY,
            proxy_url=None,
            runtime=RUNTIME,
            build_readiness=build_readiness,
        )
    assert not output.exists()


@pytest.mark.parametrize(
    "key_value",
    [b"short", base64.b64encode(b"short").decode(), "not base64!", bytearray(32), 1],
)
def test_key_loader_rejects_everything_except_exact_bytes_or_strict_base64(key_value):
    with pytest.raises(InvalidProfileBundle, match="key is invalid"):
        load_profile_bundle_key(key_value)  # type: ignore[arg-type]


def test_key_loader_accepts_exact_raw_and_base64_key():
    assert load_profile_bundle_key(KEY) == KEY
    assert load_profile_bundle_key(base64.b64encode(KEY).decode("ascii")) == KEY


@pytest.mark.parametrize("bad_limit", [0, -1, True, 1.5, "1"])
def test_constructor_rejects_non_positive_or_ambiguous_limits(bad_limit):
    with pytest.raises(InvalidProfileBundle, match="limit is invalid"):
        ProfileBundleCodec(KEY, max_bundle_bytes=bad_limit)  # type: ignore[arg-type]


def test_constructor_rejects_file_limit_above_member_limit():
    with pytest.raises(InvalidProfileBundle, match="limit is invalid"):
        ProfileBundleCodec(KEY, max_files=3, max_members=2)


@pytest.mark.parametrize(
    "platform,browser_version,wrapper_version",
    [
        ("darwin-arm64", "146.0.7680.177.5", "0.5.6"),
        ("windows-amd64", "146.0.7680.177.5", "0.5.6"),
        ("linux-x64", "146.0.7680.177.5", "0.5.6"),
        ("linux-amd64", "146", "0.5.6"),
        ("linux-amd64", "146.0.7680.177.5", "dev"),
    ],
)
def test_runtime_descriptor_only_accepts_exact_linux_cloak_identity(
    platform: str,
    browser_version: str,
    wrapper_version: str,
):
    with pytest.raises(IncompatibleProfileBundle, match="exact Linux"):
        ProfileRuntimeDescriptor(platform, browser_version, wrapper_version)


@pytest.mark.parametrize(
    "native_platform,expected_platform",
    [("linux-x64", "linux-amd64"), ("linux-arm64", "linux-arm64")],
)
def test_current_runtime_descriptor_is_safe_and_normalizes_cloak_platform(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_platform: str,
    expected_platform: str,
):
    import cloakbrowser

    binary_path = tmp_path / "synthetic-chrome"
    binary_path.write_bytes(b"synthetic executable")
    binary_path.chmod(0o700)
    monkeypatch.setattr(
        cloakbrowser,
        "binary_info",
        lambda: {
            "installed": True,
            "platform": native_platform,
            "version": RUNTIME.browser_version,
            "binary_path": str(binary_path),
        },
    )
    monkeypatch.setattr(cloakbrowser, "__version__", RUNTIME.wrapper_version)

    descriptor = current_cloak_runtime_descriptor()
    assert descriptor == ProfileRuntimeDescriptor(
        expected_platform,
        RUNTIME.browser_version,
        RUNTIME.wrapper_version,
    )
    assert str(binary_path) not in repr(descriptor)


@pytest.mark.parametrize(
    "binary",
    [
        {"installed": False, "platform": "linux-x64", "version": "146.0.7680.1"},
        {"installed": True, "platform": "darwin-arm64", "version": "146.0.7680.1"},
        {"installed": True, "platform": "linux-x64", "version": None},
    ],
)
def test_current_runtime_descriptor_fails_closed_without_installed_linux_binary(
    monkeypatch: pytest.MonkeyPatch,
    binary: dict[str, object],
):
    import cloakbrowser

    monkeypatch.setattr(cloakbrowser, "binary_info", lambda: binary)
    monkeypatch.setattr(cloakbrowser, "__version__", RUNTIME.wrapper_version)
    with pytest.raises(IncompatibleProfileBundle, match="installed exact Linux"):
        current_cloak_runtime_descriptor()


def test_current_runtime_descriptor_rejects_unmeasurable_binary_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import cloakbrowser

    binary_path = tmp_path / "synthetic-chrome"
    binary_path.write_bytes(b"synthetic executable")
    binary_path.chmod(0o700)
    monkeypatch.setenv("CLOAKBROWSER_BINARY_PATH", str(binary_path))
    monkeypatch.setattr(
        cloakbrowser,
        "binary_info",
        lambda: {
            "installed": True,
            "platform": "linux-x64",
            "version": RUNTIME.browser_version,
            "binary_path": str(binary_path),
        },
    )
    monkeypatch.setattr(cloakbrowser, "__version__", RUNTIME.wrapper_version)
    with pytest.raises(IncompatibleProfileBundle, match="installed exact Linux"):
        current_cloak_runtime_descriptor()


@pytest.mark.parametrize(
    "expected_runtime",
    [
        ProfileRuntimeDescriptor("linux-arm64", RUNTIME.browser_version, RUNTIME.wrapper_version),
        ProfileRuntimeDescriptor("linux-amd64", "146.0.7680.177.4", RUNTIME.wrapper_version),
        ProfileRuntimeDescriptor("linux-amd64", RUNTIME.browser_version, "0.5.5"),
    ],
)
def test_extract_requires_descriptor_equality_for_every_runtime_dimension(
    tmp_path: Path,
    expected_runtime: ProfileRuntimeDescriptor,
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle")
    with pytest.raises(IncompatibleProfileBundle, match="runtime does not match"):
        ProfileBundleCodec(KEY).extract(
            bundle,
            tmp_path / "destination",
            expected_account_id=ACCOUNT_ID,
            expected_fingerprint_key=FINGERPRINT_KEY,
            expected_runtime=expected_runtime,
        )
    assert not (tmp_path / "destination").exists()
    assert not _temporary_artifacts(tmp_path)


@pytest.mark.parametrize("mutation", ["ciphertext", "tag", "magic", "truncated"])
def test_tamper_wrong_format_or_truncation_never_publishes(
    tmp_path: Path,
    mutation: str,
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle")
    raw = bytearray(bundle.read_bytes())
    if mutation == "ciphertext":
        raw[25] ^= 1
    elif mutation == "tag":
        raw[-1] ^= 1
    elif mutation == "magic":
        raw[0] ^= 1
    else:
        raw = raw[:20]
    bundle.write_bytes(raw)

    with pytest.raises(InvalidProfileBundle):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()
    assert not _temporary_artifacts(tmp_path)


def test_wrong_key_and_wrong_account_aad_fail_before_destination_creation(tmp_path: Path):
    bundle = _encrypted_bundle(tmp_path / "input.bundle")
    with pytest.raises(InvalidProfileBundle, match="authentication failed"):
        _extract(ProfileBundleCodec(OTHER_KEY), bundle, tmp_path / "wrong-key")
    with pytest.raises(InvalidProfileBundle, match="authentication failed"):
        ProfileBundleCodec(KEY).extract(
            bundle,
            tmp_path / "wrong-account",
            expected_account_id=OTHER_ACCOUNT_ID,
            expected_fingerprint_key=FINGERPRINT_KEY,
            expected_runtime=RUNTIME,
        )
    assert not (tmp_path / "wrong-key").exists()
    assert not (tmp_path / "wrong-account").exists()


def test_fingerprint_identity_mismatch_cleans_staging(tmp_path: Path):
    bundle = _encrypted_bundle(tmp_path / "input.bundle")
    with pytest.raises(InvalidProfileBundle, match="identity does not match"):
        ProfileBundleCodec(KEY).extract(
            bundle,
            tmp_path / "destination",
            expected_account_id=ACCOUNT_ID,
            expected_fingerprint_key=OTHER_FINGERPRINT_KEY,
            expected_runtime=RUNTIME,
        )
    assert not (tmp_path / "destination").exists()
    assert not _temporary_artifacts(tmp_path)


@pytest.mark.parametrize(
    "name",
    [
        "/profile/escape",
        "profile/../escape",
        "profile/a/../../escape",
        "profile/a/./file",
        "profile/a//file",
        r"profile\windows\escape",
    ],
)
def test_archive_rejects_absolute_traversal_ambiguous_and_windows_paths(
    tmp_path: Path,
    name: str,
):
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        members=[_tar_member(name, b"bad")],
    )
    with pytest.raises(InvalidProfileBundle, match="invalid paths"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()


@pytest.mark.parametrize("name", ["profile/control\x00name", "profile/control\nname"])
def test_path_validator_rejects_control_characters_before_tar_normalization(name: str):
    with pytest.raises(InvalidProfileBundle, match="invalid paths"):
        bundle_module._portable_path_parts(name, source=False)


def test_archive_rejects_excessive_path_depth(tmp_path: Path):
    deep_name = "profile/" + "/".join(f"d{index}" for index in range(65))
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        members=[_tar_member(deep_name, b"x")],
    )
    with pytest.raises(InvalidProfileBundle, match="invalid paths"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")


@pytest.mark.parametrize(
    "members",
    [
        [
            _tar_member("profile/Foo/one", b"1"),
            _tar_member("profile/foo/two", b"2"),
        ],
        [
            _tar_member("profile/straße/one", b"1"),
            _tar_member("profile/strasse/two", b"2"),
        ],
        [
            _tar_member("profile/café/one", b"1"),
            _tar_member("profile/café/two", b"2"),
        ],
        [
            _tar_member("profile/parent", b"file"),
            _tar_member("profile/parent/child", b"child"),
        ],
        [
            _tar_member("profile/duplicate", b"one"),
            _tar_member("profile/duplicate", b"two"),
        ],
    ],
)
def test_archive_rejects_casefold_normalization_ancestor_and_duplicate_conflicts(
    tmp_path: Path,
    members: list[tuple[tarfile.TarInfo, bytes]],
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle", members=members)
    with pytest.raises(InvalidProfileBundle, match="paths conflict"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()


@pytest.mark.parametrize(
    "member_type,linkname",
    [
        (tarfile.SYMTYPE, "../../escape"),
        (tarfile.LNKTYPE, "profile/other"),
        (tarfile.FIFOTYPE, ""),
        (tarfile.CHRTYPE, ""),
    ],
)
def test_archive_rejects_links_and_special_members(
    tmp_path: Path,
    member_type: bytes,
    linkname: str,
):
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        members=[
            _tar_member(
                "profile/unsafe",
                member_type=member_type,
                linkname=linkname,
            )
        ],
    )
    with pytest.raises(InvalidProfileBundle, match="unsupported entries"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")


@pytest.mark.parametrize(
    "codec,members",
    [
        (
            ProfileBundleCodec(KEY, max_files=1, max_members=3),
            [
                _tar_member("profile/a", b"1"),
                _tar_member("profile/b", b"2"),
            ],
        ),
        (
            ProfileBundleCodec(KEY, max_files=2, max_members=2),
            [
                _tar_member("profile/a/", member_type=tarfile.DIRTYPE),
                _tar_member("profile/a/b/", member_type=tarfile.DIRTYPE),
                _tar_member("profile/a/b/file", b"1"),
            ],
        ),
        (
            ProfileBundleCodec(KEY, max_member_bytes=2),
            [_tar_member("profile/large", b"123")],
        ),
        (
            ProfileBundleCodec(KEY, max_unpacked_bytes=3),
            [
                _tar_member("profile/a", b"12"),
                _tar_member("profile/b", b"34"),
            ],
        ),
    ],
)
def test_archive_file_member_and_size_limits_are_independent_and_fail_closed(
    tmp_path: Path,
    codec: ProfileBundleCodec,
    members: list[tuple[tarfile.TarInfo, bytes]],
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle", members=members)
    with pytest.raises(InvalidProfileBundle, match="exceeds limits"):
        _extract(codec, bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()


def test_decompressed_tar_metadata_is_bounded_before_tarfile_can_allocate_it(
    tmp_path: Path,
):
    member, data = _tar_member("profile/file", b"x")
    member.pax_headers = {"comment": "x" * (2 * 1024 * 1024)}
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        members=[(member, data)],
    )
    codec = ProfileBundleCodec(
        KEY,
        max_unpacked_bytes=1,
        max_files=1,
        max_members=1,
    )
    with pytest.raises(InvalidProfileBundle, match="exceeds limits"):
        _extract(codec, bundle, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()
    assert not _temporary_artifacts(tmp_path)


@pytest.mark.parametrize(
    "manifest",
    [
        _manifest(schema=True),
        _manifest(created_at="2026-08-10T00:00:00"),
        _manifest(browser_engine="chromium"),
        {**_manifest(), "unexpected": "field"},
        _manifest(browser_platform="darwin-arm64"),
    ],
)
def test_manifest_schema_time_engine_fields_and_runtime_are_strict(
    tmp_path: Path,
    manifest: dict[str, object],
):
    bundle = _encrypted_bundle(tmp_path / "input.bundle", manifest=manifest)
    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")


def test_manifest_must_be_first_and_unique(tmp_path: Path):
    raw_manifest = json.dumps(_manifest()).encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        profile_member, profile_data = _tar_member("profile/file", b"x")
        tar.addfile(profile_member, io.BytesIO(profile_data))
        manifest_member, _ = _tar_member("bundle.json", raw_manifest)
        tar.addfile(manifest_member, io.BytesIO(raw_manifest))
    nonce = b"\x21" * 12
    encrypted = AESGCM(KEY).encrypt(
        nonce,
        archive.getvalue(),
        bundle_module._bundle_aad(ACCOUNT_ID),
    )
    bundle = tmp_path / "input.bundle"
    bundle.write_bytes(PROFILE_BUNDLE_MAGIC + nonce + encrypted)

    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        _extract(ProfileBundleCodec(KEY), bundle, tmp_path / "destination")


def test_export_failure_preserves_existing_output_and_removes_temporary_file(tmp_path: Path):
    profile = _make_profile(tmp_path)
    output = tmp_path / "profile.bundle"
    output.write_bytes(b"previous-good-bundle")
    codec = ProfileBundleCodec(KEY, max_bundle_bytes=64)

    with pytest.raises(InvalidProfileBundle, match="exceeds size limit"):
        codec.export(
            output,
            account_id=ACCOUNT_ID,
            profile_dir=profile,
            fingerprint_key=FINGERPRINT_KEY,
            proxy_url=PROXY_URL,
            runtime=RUNTIME,
        )

    assert output.read_bytes() == b"previous-good-bundle"
    assert not _temporary_artifacts(tmp_path)


def test_source_replacement_after_scan_is_rejected_before_external_content_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    profile = _make_profile(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    (external / "Network").mkdir()
    (external / "Network" / "Cookies").write_text("must-not-be-read")
    output = tmp_path / "profile.bundle"
    output.write_bytes(b"previous-good-bundle")
    codec = ProfileBundleCodec(KEY)
    original = codec._write_encrypted_bundle

    def replace_directory_then_write(output_path: Path, **kwargs):
        shutil_target = profile / "Default"
        for child in sorted(shutil_target.rglob("*"), reverse=True):
            if child.is_file():
                child.unlink()
            else:
                child.rmdir()
        shutil_target.rmdir()
        shutil_target.symlink_to(external, target_is_directory=True)
        return original(output_path, **kwargs)

    monkeypatch.setattr(codec, "_write_encrypted_bundle", replace_directory_then_write)
    with pytest.raises(InvalidProfileBundle, match="changed during export"):
        codec.export(
            output,
            account_id=ACCOUNT_ID,
            profile_dir=profile,
            fingerprint_key=FINGERPRINT_KEY,
            proxy_url=PROXY_URL,
            runtime=RUNTIME,
        )
    assert output.read_bytes() == b"previous-good-bundle"
    assert not _temporary_artifacts(tmp_path)


def test_authenticated_late_archive_failure_removes_partially_extracted_staging(
    tmp_path: Path,
):
    bundle = _encrypted_bundle(
        tmp_path / "input.bundle",
        members=[
            _tar_member("profile/good", b"already-written"),
            _tar_member("profile/../escape", b"bad"),
        ],
    )
    destination = tmp_path / "destination"
    with pytest.raises(InvalidProfileBundle):
        _extract(ProfileBundleCodec(KEY), bundle, destination)
    assert not destination.exists()
    assert not (tmp_path / "escape").exists()
    assert not _temporary_artifacts(tmp_path)


def test_export_rejects_empty_dirty_link_special_and_in_tree_output(tmp_path: Path):
    codec = ProfileBundleCodec(KEY)
    empty = tmp_path / "empty"
    empty.mkdir()
    common = dict(
        account_id=ACCOUNT_ID,
        fingerprint_key=FINGERPRINT_KEY,
        proxy_url=None,
        runtime=RUNTIME,
    )
    with pytest.raises(InvalidProfileBundle, match="profile is empty"):
        codec.export(tmp_path / "empty.bundle", profile_dir=empty, **common)

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "SingletonLock").write_text("locked")
    with pytest.raises(InvalidProfileBundle, match="not cleanly closed"):
        codec.export(tmp_path / "dirty.bundle", profile_dir=dirty, **common)

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "real").write_text("x")
    (linked / "link").symlink_to(linked / "real")
    with pytest.raises(InvalidProfileBundle, match="unsupported entries"):
        codec.export(tmp_path / "linked.bundle", profile_dir=linked, **common)

    special = tmp_path / "special"
    special.mkdir()
    os.mkfifo(special / "fifo")
    with pytest.raises(InvalidProfileBundle, match="unsupported entries"):
        codec.export(tmp_path / "special.bundle", profile_dir=special, **common)

    normal = _make_profile(tmp_path / "normal-root")
    with pytest.raises(InvalidProfileBundle, match="output is invalid"):
        codec.export(normal / "inside.bundle", profile_dir=normal, **common)


def test_source_and_archive_casefold_registries_reject_ancestor_aliases():
    source_registry = bundle_module._PortablePathRegistry(source=True)
    source_registry.add("Foo/one", is_dir=False)
    with pytest.raises(InvalidProfileBundle, match="profile paths conflict"):
        source_registry.add("foo/two", is_dir=False)

    archive_registry = bundle_module._PortablePathRegistry(source=False)
    archive_registry.add("profile/Café/one", is_dir=False)
    with pytest.raises(InvalidProfileBundle, match="bundle paths conflict"):
        archive_registry.add("profile/Café/two", is_dir=False)


def test_destination_must_be_absent_and_input_must_not_be_symlink(tmp_path: Path):
    bundle = _encrypted_bundle(tmp_path / "input.bundle")
    destination = tmp_path / "destination"
    destination.mkdir()
    with pytest.raises(InvalidProfileBundle, match="must not exist"):
        _extract(ProfileBundleCodec(KEY), bundle, destination)

    link = tmp_path / "bundle-link"
    link.symlink_to(bundle)
    with pytest.raises(InvalidProfileBundle, match="input is invalid"):
        _extract(ProfileBundleCodec(KEY), link, tmp_path / "other")


def test_export_rejects_broken_output_symlink_without_touching_target(tmp_path: Path):
    profile = _make_profile(tmp_path)
    output = tmp_path / "output.bundle"
    output.symlink_to(tmp_path / "missing-target")
    with pytest.raises(InvalidProfileBundle, match="output is invalid"):
        ProfileBundleCodec(KEY).export(
            output,
            account_id=ACCOUNT_ID,
            profile_dir=profile,
            fingerprint_key=FINGERPRINT_KEY,
            proxy_url=None,
            runtime=RUNTIME,
        )
    assert output.is_symlink()
    assert not (tmp_path / "missing-target").exists()


def test_manifest_private_dict_is_explicit_but_repr_never_discloses_proxy():
    manifest = ProfileBundleManifest(
        schema=1,
        account_id=ACCOUNT_ID,
        created_at="2026-08-10T00:00:00Z",
        browser_engine="cloakbrowser-chromium",
        browser_platform=RUNTIME.platform,
        browser_version=RUNTIME.browser_version,
        wrapper_version=RUNTIME.wrapper_version,
        fingerprint_key=FINGERPRINT_KEY,
        proxy_url=PROXY_URL,
    )
    assert manifest.to_dict()["proxy_url"] == PROXY_URL
    assert "build_readiness" not in manifest.to_dict()
    assert PROXY_URL not in repr(manifest)
    assert PROXY_URL not in repr(ProfileBundleCodec(KEY))

    with pytest.raises(InvalidProfileBundle, match="manifest is invalid"):
        ProfileBundleManifest(
            schema=1,
            account_id=ACCOUNT_ID,
            created_at="2026-08-10T00:00:00Z",
            browser_engine="cloakbrowser-chromium",
            browser_platform=RUNTIME.platform,
            browser_version=RUNTIME.browser_version,
            wrapper_version=RUNTIME.wrapper_version,
            fingerprint_key=FINGERPRINT_KEY,
            build_readiness=(
                PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED
            ),
            proxy_url=PROXY_URL,
        )
