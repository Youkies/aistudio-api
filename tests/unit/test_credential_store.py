from __future__ import annotations

import json
import stat

import pytest

from aistudio_api.infrastructure.account.credential_store import (
    AccountCredentials,
    CredentialStore,
    InvalidCredentialRecord,
)


def _record(account_id: str = "acc_one", **overrides) -> AccountCredentials:
    fields = {
        "account_id": account_id,
        "email": "user@gmail.com",
        "password": "Passw0rd!",
        "recovery_email": "backup@outlook.com",
        "totp_secret": "JBSWY3DPEHPK3PXP",
        "proxy_url": "http://user:secret@proxy.example.com:8080",
    }
    fields.update(overrides)
    return AccountCredentials(**fields)


def test_record_roundtrips_in_plaintext(tmp_path):
    store = CredentialStore(tmp_path)

    stored = store.put(_record())
    loaded = store.get("acc_one")

    assert loaded == stored
    assert loaded.password == "Passw0rd!"
    on_disk = json.loads((tmp_path / "acc_one" / "credentials.json").read_text())
    assert on_disk["password"] == "Passw0rd!"
    assert on_disk["totp_secret"] == "JBSWY3DPEHPK3PXP"


def test_record_file_is_owner_only(tmp_path):
    store = CredentialStore(tmp_path)
    store.put(_record())

    mode = (tmp_path / "acc_one" / "credentials.json").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_put_preserves_created_at_and_advances_updated_at(tmp_path):
    store = CredentialStore(tmp_path)
    first = store.put(_record())

    second = store.put(_record(password="rotated"))

    assert second.created_at == first.created_at
    assert second.updated_at >= first.updated_at
    assert second.password == "rotated"


def test_update_applies_partial_changes(tmp_path):
    store = CredentialStore(tmp_path)
    store.put(_record())

    updated = store.update("acc_one", note="主力号", enabled=False)

    assert updated.note == "主力号"
    assert updated.enabled is False
    assert updated.password == "Passw0rd!"
    assert store.get("acc_one").enabled is False


def test_update_rejects_unknown_fields(tmp_path):
    store = CredentialStore(tmp_path)
    store.put(_record())

    with pytest.raises(InvalidCredentialRecord):
        store.update("acc_one", created_at="1999-01-01T00:00:00+00:00")


def test_update_returns_none_for_unknown_account(tmp_path):
    assert CredentialStore(tmp_path).update("acc_missing", note="x") is None


def test_list_all_skips_unreadable_and_mismatched_records(tmp_path):
    store = CredentialStore(tmp_path)
    store.put(_record("acc_one"))
    store.put(_record("acc_two", email="second@gmail.com"))

    (tmp_path / "acc_broken").mkdir()
    (tmp_path / "acc_broken" / "credentials.json").write_text("{not json")
    (tmp_path / "acc_mismatch").mkdir()
    (tmp_path / "acc_mismatch" / "credentials.json").write_text(
        json.dumps({"account_id": "acc_one", "email": "x@gmail.com", "password": "p"})
    )

    assert sorted(store.list_all()) == ["acc_one", "acc_two"]


def test_delete_reports_whether_a_record_existed(tmp_path):
    store = CredentialStore(tmp_path)
    store.put(_record())

    assert store.delete("acc_one") is True
    assert store.delete("acc_one") is False
    assert store.get("acc_one") is None


@pytest.mark.parametrize("account_id", ["../escape", "acc/one", "", "acc_one."])
def test_unsafe_account_ids_are_rejected(tmp_path, account_id):
    with pytest.raises(InvalidCredentialRecord):
        CredentialStore(tmp_path).path_for(account_id)


@pytest.mark.parametrize(
    ("field", "value"),
    [("email", ""), ("password", "   "), ("note", "line\nbreak")],
)
def test_malformed_fields_are_rejected(field, value):
    with pytest.raises(InvalidCredentialRecord):
        _record(**{field: value})
