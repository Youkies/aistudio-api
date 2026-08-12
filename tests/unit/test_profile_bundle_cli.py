from __future__ import annotations

import base64
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aistudio_api import main as main_module
from aistudio_api.application import profile_bundle_builder as builder_module
from aistudio_api.application.profile_bundle_builder import (
    PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS,
    ProfileBundleBuildError,
    ProfileBundleBuildResult,
)
from aistudio_api.config import settings
from aistudio_api.infrastructure.account import account_store as store_module
from aistudio_api.infrastructure.account import profile_bundle as bundle_module
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import derive_managed_account_id
from aistudio_api.infrastructure.account.profile_bundle import (
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ProfileBundleCodec,
    ProfileRuntimeDescriptor,
)


def test_profile_bundle_export_cli_outputs_only_safe_summary(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    account_id = "acc_" + "1" * 64
    fingerprint_key = "fp_" + "2" * 64
    secret = "profile-secret-that-must-not-be-printed"
    store = AccountStore(tmp_path / "accounts")
    store.save_account(
        name="Managed account",
        email=None,
        storage_state={},
        account_id=account_id,
    )
    generation = store.create_generation(
        account_id,
        fingerprint_key=fingerprint_key,
        producer="unit-test",
        source_readiness=PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    )
    profile = store.get_generation_profile_path(
        account_id,
        generation.generation_id,
    )
    assert profile is not None
    (profile / "Default").mkdir()
    (profile / "Default" / "Cookies").write_text(secret, encoding="utf-8")
    output = tmp_path / "profile.bundle"

    monkeypatch.setattr(store_module, "AccountStore", lambda: store)
    monkeypatch.setattr(settings, "profile_bundle_key", b"k" * 32)
    monkeypatch.setattr(
        bundle_module,
        "current_cloak_runtime_descriptor",
        lambda: ProfileRuntimeDescriptor(
            "linux-amd64",
            "146.0.7680.177.5",
            "0.5.6",
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-bundle-export",
            "--account-id",
            account_id,
            "--generation-id",
            generation.generation_id,
            "--output",
            str(output),
        ],
    )

    main_module.main()

    rendered = capsys.readouterr().out
    result = json.loads(rendered)
    assert result["status"] == "exported"
    assert result["readiness"] == PROFILE_BUNDLE_BUILD_READINESS_PASSED
    assert result["browser_platform"] == "linux-amd64"
    assert result["file_count"] == 1
    assert output.is_file()
    assert secret not in rendered
    assert secret.encode() not in output.read_bytes()


def test_profile_bundle_export_cli_only_treats_active_legacy_generation_as_passed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    account_id = "acc_" + "5" * 64
    store = AccountStore(tmp_path / "accounts")
    store.save_account(
        name="Managed account",
        email=None,
        storage_state={},
        account_id=account_id,
    )
    generation = store.create_generation(
        account_id,
        fingerprint_key="fp_" + "6" * 64,
        producer="profile-provisioner",
    )
    profile = store.get_generation_profile_path(
        account_id,
        generation.generation_id,
    )
    assert profile is not None
    (profile / "Default").mkdir()
    (profile / "Default" / "Cookies").write_bytes(b"unverified-state")

    monkeypatch.setattr(store_module, "AccountStore", lambda: store)
    monkeypatch.setattr(settings, "profile_bundle_key", b"k" * 32)
    monkeypatch.setattr(
        bundle_module,
        "current_cloak_runtime_descriptor",
        lambda: ProfileRuntimeDescriptor(
            "linux-amd64",
            "146.0.7680.177.5",
            "0.5.6",
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-bundle-export",
            "--account-id",
            account_id,
            "--generation-id",
            generation.generation_id,
            "--output",
            str(tmp_path / "must-not-exist.bundle"),
        ],
    )

    output = tmp_path / "must-not-exist.bundle"
    with pytest.raises(SystemExit):
        main_module.main()
    assert not output.exists()

    store.activate_generation(
        account_id,
        generation.generation_id,
        expected_revision=1,
    )
    main_module.main()
    assert output.is_file()


@pytest.mark.parametrize(
    "source_readiness",
    [
        PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
        PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ],
)
def test_profile_bundle_export_cli_preserves_blocked_source_readiness(
    monkeypatch,
    tmp_path: Path,
    capsys,
    source_readiness: str,
) -> None:
    account_id = "acc_" + "3" * 64
    fingerprint_key = "fp_" + "4" * 64
    key = b"k" * 32
    runtime = ProfileRuntimeDescriptor(
        "linux-amd64",
        "146.0.7680.177.5",
        "0.5.6",
    )
    store = AccountStore(tmp_path / "accounts")
    store.save_account(
        name="Managed account",
        email=None,
        storage_state={},
        account_id=account_id,
    )
    generation = store.create_generation(
        account_id,
        fingerprint_key=fingerprint_key,
        producer="unit-test",
        source_readiness=source_readiness,
    )
    profile = store.get_generation_profile_path(
        account_id,
        generation.generation_id,
    )
    assert profile is not None
    (profile / "Default").mkdir()
    (profile / "Default" / "Cookies").write_bytes(b"private-profile-state")
    output = tmp_path / "blocked.bundle"

    monkeypatch.setattr(store_module, "AccountStore", lambda: store)
    monkeypatch.setattr(settings, "profile_bundle_key", key)
    monkeypatch.setattr(
        bundle_module,
        "current_cloak_runtime_descriptor",
        lambda: runtime,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-bundle-export",
            "--account-id",
            account_id,
            "--generation-id",
            generation.generation_id,
            "--output",
            str(output),
        ],
    )

    main_module.main()

    result = json.loads(capsys.readouterr().out)
    assert result["readiness"] == source_readiness
    extracted = ProfileBundleCodec(key).extract(
        output,
        tmp_path / "extracted",
        expected_account_id=account_id,
        expected_fingerprint_key=fingerprint_key,
        expected_runtime=runtime,
    )
    assert extracted.manifest.build_readiness == source_readiness


@pytest.mark.parametrize(
    "readiness",
    ["project_api_key_required", PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS],
)
def test_profile_build_cli_reads_secrets_only_from_stdin_and_outputs_safe_summary(
    monkeypatch,
    tmp_path: Path,
    capsys,
    readiness: str,
) -> None:
    identity_key = b"i" * 32
    bundle_key = b"b" * 32
    email = "SENSITIVE_EMAIL_SENTINEL@example.com"
    password = "SENSITIVE_PASSWORD_SENTINEL"
    proxy = "http://user:SENSITIVE_PROXY_SENTINEL@127.0.0.1:3128"
    account_id = derive_managed_account_id(email, identity_key)
    payload = json.dumps(
        {
            "schema": 1,
            "account_id": account_id,
            "credentials": {
                "email": email,
                "password": password,
                "totp_secret": "SENSITIVE_TOTP_SENTINEL",
                "recovery_email": None,
                "ui_locale": "en-US",
            },
            "proxy_url": proxy,
            "identity_key_b64": base64.b64encode(identity_key).decode(),
            "bundle_key_b64": base64.b64encode(bundle_key).decode(),
        }
    ).encode()
    output = tmp_path / "built.bundle"
    observed: dict[str, object] = {}

    class FakeBuilder:
        async def build(self, request, output_path: Path) -> ProfileBundleBuildResult:
            observed["request"] = request
            observed["output"] = output_path
            output_path.write_bytes(b"encrypted-test-bundle")
            return ProfileBundleBuildResult(
                status="built_blocked",
                readiness=readiness,
                sha256="a" * 64,
                bundle_bytes=21,
                file_count=3,
                unpacked_bytes=1234,
                runtime=ProfileRuntimeDescriptor(
                    "linux-amd64",
                    "146.0.7680.177.5",
                    "0.5.6",
                ),
            )

    monkeypatch.setattr(builder_module, "ProfileBundleBuilder", FakeBuilder)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload)))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-build",
            "--stdin",
            "--output",
            str(output),
        ],
    )
    original_umask = os.umask(0o027)
    try:
        main_module.main()
        restored_umask = os.umask(0o027)
        os.umask(restored_umask)
        assert restored_umask == 0o027
    finally:
        os.umask(original_umask)

    result = json.loads(capsys.readouterr().out)
    assert result == {
        "browser_platform": "linux-amd64",
        "browser_version": "146.0.7680.177.5",
        "bundle_bytes": 21,
        "file_count": 3,
        "readiness": readiness,
        "sha256": "a" * 64,
        "status": "built_blocked",
        "unpacked_bytes": 1234,
        "wrapper_version": "0.5.6",
    }
    assert observed["output"] == output
    rendered = json.dumps(result)
    for secret in (
        account_id,
        email,
        password,
        proxy,
        "SENSITIVE_TOTP_SENTINEL",
        base64.b64encode(identity_key).decode(),
        base64.b64encode(bundle_key).decode(),
    ):
        assert secret not in rendered


def test_profile_build_cli_failure_is_static_and_does_not_echo_stdin(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    secret = "SENSITIVE_INVALID_STDIN_SENTINEL"
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(json.dumps({"secret": secret}).encode())),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-build",
            "--stdin",
            "--output",
            str(tmp_path / "never.bundle"),
        ],
    )

    with pytest.raises(SystemExit) as caught:
        main_module.main()

    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {
        "error_code": "profile_build_failed",
        "status": "failed",
    }
    assert secret not in captured.err


@pytest.mark.parametrize(
    "error_code",
    [
        "account_not_found",
        "captcha",
        "manual_challenge",
        "one_time_code_required",
        "identity_unverified",
        "login_email_next_disabled",
        "login_email_value_missing",
        "login_password_successor_visible",
        "login_completion_invalid",
        "profile_auth_storage_failed",
        "restarted_profile_probe_client_factory_failed",
        "restarted_profile_probe_duplicate_client",
        "restarted_profile_probe_warmup_failed",
        "restarted_profile_probe_generate_rate_limited",
        "restarted_profile_probe_generate_auth_failed",
        "restarted_profile_probe_generate_request_4xx",
        "restarted_profile_probe_generate_request_5xx",
        "restarted_profile_probe_generate_request_other",
        "restarted_profile_probe_generate_failed",
        "restarted_profile_probe_generate_botguard_failed",
        "restarted_profile_probe_generate_template_capture_failed",
        "restarted_profile_probe_generate_snapshot_failed",
        "restarted_profile_probe_generate_body_rewrite_failed",
        "restarted_profile_probe_generate_response_parse_failed",
        "restarted_profile_probe_generate_client_other_failed",
        "restarted_profile_probe_empty_output",
        "restarted_profile_probe_operation_timeout",
        "restarted_profile_probe_cleanup_failed",
        "restarted_profile_probe_failed",
        "restarted_profile_probe_timeout",
        "fresh_profile_identity_failed",
        "fresh_profile_identity_timeout",
        "profile_bundle_export_failed",
        "profile_proxy_adapter_close_failed",
        "signin_failed",
    ],
)
def test_profile_build_cli_emits_static_public_error_code_only(
    monkeypatch,
    tmp_path: Path,
    capsys,
    error_code: str,
) -> None:
    identity_key = b"i" * 32
    bundle_key = b"b" * 32
    email = "SENSITIVE_RETRYABLE_EMAIL@example.com"
    proxy = "http://user:SENSITIVE_RETRYABLE_PROXY@127.0.0.1:3128"
    account_id = derive_managed_account_id(email, identity_key)
    payload = json.dumps(
        {
            "schema": 1,
            "account_id": account_id,
            "credentials": {
                "email": email,
                "password": "SENSITIVE_RETRYABLE_PASSWORD",
                "totp_secret": None,
                "recovery_email": None,
                "ui_locale": "en-US",
            },
            "proxy_url": proxy,
            "identity_key_b64": base64.b64encode(identity_key).decode(),
            "bundle_key_b64": base64.b64encode(bundle_key).decode(),
        }
    ).encode()
    output = tmp_path / "never.bundle"

    class FailingBuilder:
        async def build(self, _request, _output_path: Path):
            raise ProfileBundleBuildError(
                "SENSITIVE_UPSTREAM_EXCEPTION_SENTINEL",
                code=error_code,
            )

    monkeypatch.setattr(builder_module, "ProfileBundleBuilder", FailingBuilder)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload)))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "aistudio-api",
            "profile-build",
            "--stdin",
            "--output",
            str(output),
        ],
    )

    with pytest.raises(SystemExit) as caught:
        main_module.main()

    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {
        "error_code": error_code,
        "status": "failed",
    }
    assert not output.exists()
    for secret in (
        account_id,
        email,
        proxy,
        "SENSITIVE_RETRYABLE_PASSWORD",
        "SENSITIVE_UPSTREAM_EXCEPTION_SENTINEL",
    ):
        assert secret not in captured.err
