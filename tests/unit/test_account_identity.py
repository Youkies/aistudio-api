from pathlib import Path

import pytest

from aistudio_api.infrastructure.account.identity import (
    InvalidAccountIdentity,
    canonicalize_google_email,
    derive_managed_account_id,
    ensure_identity_key_marker,
)


def test_google_aliases_share_one_opaque_identity() -> None:
    key = b"i" * 32

    assert canonicalize_google_email(" User.Name+pool@GoogleMail.com ") == (
        "username@gmail.com"
    )
    assert derive_managed_account_id(
        "User.Name+pool@googlemail.com",
        key,
    ) == derive_managed_account_id("username@gmail.com", key)


def test_identity_marker_binds_persistent_data_to_one_key(tmp_path: Path) -> None:
    marker = tmp_path / "data" / "identity-key.marker"
    accounts_dir = tmp_path / "data" / "accounts"
    accounts_dir.mkdir(parents=True)
    first_key = b"a" * 32
    second_key = b"b" * 32

    ensure_identity_key_marker(marker, first_key, accounts_dir=accounts_dir)
    (accounts_dir / "acc_existing").mkdir()
    ensure_identity_key_marker(marker, first_key, accounts_dir=accounts_dir)

    assert marker.stat().st_mode & 0o777 == 0o600
    assert first_key not in marker.read_bytes()
    with pytest.raises(
        InvalidAccountIdentity,
        match="does not match persistent data",
    ):
        ensure_identity_key_marker(marker, second_key, accounts_dir=accounts_dir)


def test_missing_identity_marker_rejects_existing_managed_state(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "data" / "identity-key.marker"
    accounts_dir = tmp_path / "data" / "accounts"
    accounts_dir.mkdir(parents=True)
    (accounts_dir / "registry.json").write_text(
        '{"accounts": {}}',
        encoding="utf-8",
    )

    with pytest.raises(
        InvalidAccountIdentity,
        match="missing for existing managed data",
    ):
        ensure_identity_key_marker(
            marker,
            b"a" * 32,
            accounts_dir=accounts_dir,
        )

    assert not marker.exists()


def test_identity_marker_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("unchanged", encoding="utf-8")
    marker = tmp_path / "identity-key.marker"
    marker.symlink_to(target)

    with pytest.raises(InvalidAccountIdentity):
        ensure_identity_key_marker(marker, b"a" * 32)

    assert target.read_text(encoding="utf-8") == "unchanged"
