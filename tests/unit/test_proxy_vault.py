from __future__ import annotations

import base64
import json
import multiprocessing
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from aistudio_api.infrastructure.account import proxy_vault as proxy_vault_module
from aistudio_api.infrastructure.account.proxy_vault import (
    InvalidMasterKeyError,
    InvalidProxyReferenceError,
    InvalidProxyURLError,
    ProxyReferenceNotFoundError,
    ProxyVault,
    ProxyVaultIOError,
    ProxyVaultIntegrityError,
    VAULT_SCHEMA,
    VAULT_VERSION,
)


MASTER_KEY = bytes(range(32))
OTHER_KEY = bytes(reversed(range(32)))


def _process_put_many(vault_path: str, prefix: str, count: int) -> None:
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    for index in range(count):
        vault.put(
            f"{prefix}-{index}",
            f"http://user:password@127.0.0.1:{8000 + index}",
        )


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://user:password@proxy.invalid:8080",
        "https://proxy.invalid:8443",
        "socks5://user:password@[2001:db8::1]:1080",
    ],
)
def test_put_and_resolve_supported_proxy_schemes(
    tmp_path: Path,
    proxy_url: str,
) -> None:
    vault = ProxyVault(tmp_path / "proxies.json", master_key=MASTER_KEY)

    vault.put("proxy-primary", proxy_url)

    assert vault.resolve("proxy-primary") == proxy_url
    assert vault.list_refs() == ("proxy-primary",)


def test_disk_schema_contains_only_encrypted_records_and_metadata(
    tmp_path: Path,
) -> None:
    vault_path = tmp_path / "proxies.json"
    proxy_url = "http://vault-user:vault-password@secret-host.invalid:8123"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)

    vault.put("proxy-01", proxy_url)

    payload = vault_path.read_bytes()
    document = json.loads(payload)
    assert document.keys() == {"schema", "version", "records"}
    assert document["schema"] == VAULT_SCHEMA
    assert document["version"] == VAULT_VERSION
    assert len(document["records"]) == 1
    record = document["records"][0]
    assert record.keys() == {
        "proxy_ref",
        "nonce",
        "ciphertext",
        "created_at",
        "updated_at",
    }
    assert record["proxy_ref"] == "proxy-01"
    assert proxy_url.encode() not in payload
    assert b"vault-user" not in payload
    assert b"vault-password" not in payload
    assert b"secret-host.invalid" not in payload

    nonce = base64.b64decode(record["nonce"], validate=True)
    ciphertext = base64.b64decode(record["ciphertext"], validate=True)
    aad = f"{VAULT_SCHEMA}\x00{VAULT_VERSION}\x00proxy-01".encode()
    assert len(MASTER_KEY) == 32
    assert len(nonce) == 12
    assert AESGCM(MASTER_KEY).decrypt(nonce, ciphertext, aad).decode() == proxy_url


def test_vault_and_lock_files_are_owner_only(tmp_path: Path) -> None:
    vault_path = tmp_path / "proxies.json"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    vault.put("proxy-01", "http://proxy.invalid:8080")

    lock_path = tmp_path / ".proxies.json.lock"
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

    vault_path.chmod(0o644)
    assert vault.list_refs() == ("proxy-01",)
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600


def test_put_overwrites_ciphertext_but_preserves_created_timestamp(
    tmp_path: Path,
) -> None:
    vault_path = tmp_path / "proxies.json"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    vault.put("proxy-01", "http://first.invalid:8080")
    first = json.loads(vault_path.read_text())["records"][0]

    vault.put("proxy-01", "http://second.invalid:8081")
    second = json.loads(vault_path.read_text())["records"][0]

    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] >= first["updated_at"]
    assert second["nonce"] != first["nonce"]
    assert second["ciphertext"] != first["ciphertext"]
    assert vault.resolve("proxy-01") == "http://second.invalid:8081"


def test_delete_and_sorted_list_refs(tmp_path: Path) -> None:
    vault = ProxyVault(tmp_path / "proxies.json", master_key=MASTER_KEY)
    vault.put("proxy-z", "http://z.invalid:8080")
    vault.put("proxy-a", "http://a.invalid:8080")

    assert vault.list_refs() == ("proxy-a", "proxy-z")
    assert vault.delete("proxy-a") is True
    assert vault.delete("proxy-a") is False
    assert vault.list_refs() == ("proxy-z",)
    with pytest.raises(ProxyReferenceNotFoundError) as caught:
        vault.resolve("proxy-a")
    assert "proxy-a" not in str(caught.value)


def test_key_must_be_explicit_and_exactly_32_bytes(tmp_path: Path) -> None:
    with pytest.raises(InvalidMasterKeyError):
        ProxyVault(tmp_path / "proxies.json", master_key=b"short")
    with pytest.raises(InvalidMasterKeyError):
        ProxyVault(
            tmp_path / "proxies.json",
            master_key=bytearray(32),  # type: ignore[arg-type]
        )

    vault = ProxyVault(tmp_path / "proxies.json")
    with pytest.raises(InvalidMasterKeyError):
        vault.list_refs()
    vault.put(
        "proxy-01",
        "http://proxy.invalid:8080",
        master_key=MASTER_KEY,
    )
    assert vault.resolve("proxy-01", master_key=MASTER_KEY) == (
        "http://proxy.invalid:8080"
    )


@pytest.mark.parametrize(
    "proxy_ref",
    ["", "../proxy", "proxy/ref", "proxy ref", "http://proxy", "a" * 129],
)
def test_proxy_reference_must_be_strictly_opaque(
    tmp_path: Path,
    proxy_ref: str,
) -> None:
    vault = ProxyVault(tmp_path / "proxies.json", master_key=MASTER_KEY)
    with pytest.raises(InvalidProxyReferenceError):
        vault.put(proxy_ref, "http://proxy.invalid:8080")


@pytest.mark.parametrize(
    "proxy_url",
    [
        "ftp://sentinel-user:sentinel-password@sentinel-host.invalid:21",
        "http://sentinel-host.invalid:8080/private",
        "http://sentinel-host.invalid:8080?secret=sentinel-password",
        "http://sentinel-host.invalid:99999",
        "http://sentinel-host.invalid:8080\nheader: injected",
        "not-a-proxy-url",
    ],
)
def test_invalid_url_errors_never_echo_endpoint_secrets(
    tmp_path: Path,
    proxy_url: str,
) -> None:
    vault = ProxyVault(tmp_path / "sentinel-host.invalid.json", master_key=MASTER_KEY)
    with pytest.raises(InvalidProxyURLError) as caught:
        vault.put("proxy-01", proxy_url)

    rendered = f"{caught.value!s} {caught.value!r} {vault!r}"
    assert "sentinel-user" not in rendered
    assert "sentinel-password" not in rendered
    assert "sentinel-host.invalid" not in rendered
    assert repr(vault) == "ProxyVault()"


def test_wrong_key_fails_closed_without_modifying_vault(tmp_path: Path) -> None:
    vault_path = tmp_path / "proxies.json"
    ProxyVault(vault_path, master_key=MASTER_KEY).put(
        "proxy-01",
        "http://user:password@secret-host.invalid:8080",
    )
    before = vault_path.read_bytes()
    wrong = ProxyVault(vault_path, master_key=OTHER_KEY)

    with pytest.raises(ProxyVaultIntegrityError) as caught:
        wrong.resolve("proxy-01")
    with pytest.raises(ProxyVaultIntegrityError):
        wrong.put("proxy-02", "http://another.invalid:8080")

    assert vault_path.read_bytes() == before
    rendered = f"{caught.value!s} {caught.value!r}"
    assert "secret-host.invalid" not in rendered
    assert "user" not in rendered
    assert "password" not in rendered


def test_ciphertext_corruption_fails_closed(tmp_path: Path) -> None:
    vault_path = tmp_path / "proxies.json"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    vault.put("proxy-01", "http://proxy.invalid:8080")
    document = json.loads(vault_path.read_text())
    ciphertext = bytearray(base64.b64decode(document["records"][0]["ciphertext"]))
    ciphertext[0] ^= 1
    document["records"][0]["ciphertext"] = base64.b64encode(ciphertext).decode()
    vault_path.write_text(json.dumps(document))

    with pytest.raises(ProxyVaultIntegrityError):
        vault.resolve("proxy-01")
    with pytest.raises(ProxyVaultIntegrityError):
        vault.list_refs()


def test_aad_prevents_records_from_being_relabelled(tmp_path: Path) -> None:
    vault_path = tmp_path / "proxies.json"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    vault.put("proxy-a", "http://a.invalid:8080")
    vault.put("proxy-b", "http://b.invalid:8080")
    document = json.loads(vault_path.read_text())
    first, second = document["records"]
    first["nonce"], second["nonce"] = second["nonce"], first["nonce"]
    first["ciphertext"], second["ciphertext"] = (
        second["ciphertext"],
        first["ciphertext"],
    )
    vault_path.write_text(json.dumps(document))

    with pytest.raises(ProxyVaultIntegrityError):
        vault.resolve("proxy-a")


@pytest.mark.parametrize(
    "document",
    [
        b"not-json",
        json.dumps(
            {"schema": VAULT_SCHEMA, "version": VAULT_VERSION + 1, "records": []}
        ).encode(),
        json.dumps(
            {
                "schema": VAULT_SCHEMA,
                "version": VAULT_VERSION,
                "records": [],
                "unexpected": True,
            }
        ).encode(),
    ],
)
def test_malformed_or_unknown_schema_fails_closed(
    tmp_path: Path,
    document: bytes,
) -> None:
    vault_path = tmp_path / "proxies.json"
    vault_path.write_bytes(document)
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)

    with pytest.raises(ProxyVaultIntegrityError):
        vault.list_refs()


def test_atomic_replace_failure_preserves_previous_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault_path = tmp_path / "proxies.json"
    vault = ProxyVault(vault_path, master_key=MASTER_KEY)
    vault.put("proxy-01", "http://first.invalid:8080")
    before = vault_path.read_bytes()

    def fail_replace(_source: object, _destination: object) -> None:
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(proxy_vault_module.os, "replace", fail_replace)
    with pytest.raises(ProxyVaultIOError) as caught:
        vault.put("proxy-02", "http://second.invalid:8080")

    assert vault_path.read_bytes() == before
    assert not list(tmp_path.glob(".proxies.json.*.tmp"))
    assert "synthetic" not in str(caught.value)


def test_fcntl_lock_preserves_all_cross_process_updates(tmp_path: Path) -> None:
    vault_path = tmp_path / "proxies.json"
    context = multiprocessing.get_context("spawn")
    processes = [
        context.Process(
            target=_process_put_many,
            args=(str(vault_path), f"worker-{worker}", 4),
        )
        for worker in range(4)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0

    refs = ProxyVault(vault_path, master_key=MASTER_KEY).list_refs()
    assert len(refs) == 16
    assert set(refs) == {
        f"worker-{worker}-{index}"
        for worker in range(4)
        for index in range(4)
    }
